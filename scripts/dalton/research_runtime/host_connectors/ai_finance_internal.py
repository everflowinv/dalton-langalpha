"""AI + Finance Daily internal admin routes for `dalton-research-host` (Everflow-only, excluded from Core).

Migrates the 5 `/internal/ai-finance/*` admin routes from `researchdata_bridge.py`
with identical request validation, 1 MiB / 256 KiB request body caps, error codes,
timeout/process-group reaping, response sanitization, and in-process `AlphaEngineConnector`
invocation (sharing SQLite v4 cache, rate limiter, and usage ledgers without loopback HTTP).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import uuid

from src.dalton.capabilities import (
    CapabilityId,
    ConnectorCutoverState,
    resolve_connector_cutover_state,
)
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.app import DEFAULT_INTERNAL_BODY_READ_TIMEOUT_S
from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY
from src.dalton.research_host.connector_registry import ConnectorRegistry

from .market_digest_internal import _market_digest_embed_base_env, read_host_env_file_key

logger = logging.getLogger("dalton-research-host.ai-finance")

DEFAULT_INTERNAL_REQUEST_BYTES = 256 * 1024  # 256 KiB
AI_FINANCE_SIGNALS_REQUEST_BYTES = 1024 * 1024  # 1 MiB (three research objects)
AI_FINANCE_REPORT_REQUEST_BYTES = 1024 * 1024  # 1 MiB (daily markdown plus news keys)

_REPO_ROOT = Path(__file__).resolve().parents[4]

_AI_FINANCE_RESPONSE_BYTES = 128 * 1024
_AI_FINANCE_ERROR_KEYS = (
    "ok",
    "code",
    "error",
    "batch_id",
    "resource",
    "doc_id",
    "offset",
    "max_chars",
    "total_chars",
    "content_sha256",
    "profile",
    "window",
    "stages",
    "reused",
    "errors",
    "inconsistent",
    "recovered",
    "manifest_ready",
    "candidate_doc_ids",
)
_AI_FINANCE_503 = frozenset(
    {
        "not_configured",
        "config_invalid",
        "prepare_failed",
        "read_failed",
    }
)

_AI_FINANCE_SIGNALS_RESPONSE_BYTES = 128 * 1024
_AI_FINANCE_SIGNALS_503 = frozenset(
    {
        "not_configured",
        "config_invalid",
        "interpreter_not_configured",
        "signal_failed",
        "signal_timeout",
        "batch_not_ready",
    }
)
_AI_FINANCE_SIGNALS_ERROR_KEYS = (
    "action",
    "batch_id",
    "profile",
    "status",
    "reason",
    "bundle_hash",
    "reused",
)
_AI_FINANCE_SIGNALS_SUCCESS_KEYS = {
    "save": frozenset(
        {
            "ok",
            "action",
            "code",
            "batch_id",
            "profile",
            "bundle_hash",
            "manifest_sha256",
            "status",
            "embedding_model",
            "embedding_dim",
            "record_counts",
            "reused",
        }
    ),
    "compare": frozenset(
        {
            "ok",
            "action",
            "code",
            "batch_id",
            "profile",
            "bundle_hash",
            "manifest_sha256",
            "status",
            "embedding_model",
            "embedding_dim",
            "reused",
            "search_modes",
            "history_signals_before_ingest",
            "history_embedded_signals_before_ingest",
            "history_embedding_status_before_ingest",
            "comparison_count",
            "content_sha256",
            "total_chars",
        }
    ),
    "ingest": frozenset(
        {
            "ok",
            "action",
            "code",
            "batch_id",
            "profile",
            "bundle_hash",
            "manifest_sha256",
            "status",
            "embedding_model",
            "embedding_dim",
            "reused",
            "inserted",
            "updated",
            "embedding_errors",
            "signals",
            "embedded_signals",
            "embedding_status",
            "embedding_coverage_pct",
            "configured_embedding_model",
            "configured_embedding_dim",
        }
    ),
    "stats": frozenset(
        {
            "ok",
            "action",
            "code",
            "batch_id",
            "profile",
            "bundle_hash",
            "status",
            "reused",
            "signals",
            "embedded_signals",
            "embedded_signals_any_model",
            "embedding_status",
            "embedding_coverage_pct",
            "configured_embedding_model",
            "configured_embedding_dim",
            "signals_by_source",
            "signals_by_direction",
        }
    ),
    "read": frozenset(
        {
            "ok",
            "action",
            "code",
            "batch_id",
            "profile",
            "bundle_hash",
            "offset",
            "max_chars",
            "total_chars",
            "content_sha256",
            "next_offset",
            "complete",
            "text",
        }
    ),
}

_AI_FINANCE_REPORT_RESPONSE_BYTES = 384 * 1024
_AI_FINANCE_REPORT_503 = frozenset(
    {
        "not_configured",
        "config_invalid",
        "report_failed",
        "report_timeout",
    }
)
_AI_FINANCE_REPORT_ERROR_KEYS = (
    "action",
    "batch_id",
    "profile",
    "status",
    "reason",
    "bundle_hash",
    "reused",
    "seen_status",
    "violation_count",
)
_AI_FINANCE_REPORT_SUCCESS_KEYS = frozenset(
    {
        "ok",
        "action",
        "code",
        "batch_id",
        "profile",
        "owner_user_id",
        "report_run_id",
        "bundle_hash",
        "generation",
        "manifest_sha256",
        "body_sha256",
        "content_sha256",
        "seen_status",
        "reused",
        "news_count",
        "github_count",
        "card",
        "cards",
        "offset",
        "max_chars",
        "total_chars",
        "next_offset",
        "complete",
        "text",
    }
)

_AI_FINANCE_VIOLATION_CREDENTIAL = re.compile(
    r"(?i)(?<![\w.-])(?:"
    r"bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|sk-[A-Za-z0-9-]{16,}"
    r"|(?:api[_-]?key|secret|token|password|passwd|authorization)(?![\w.-])\s*[:=]\s*[^\s,，。;]+"
    r")"
)
_AI_FINANCE_VIOLATION_URL = re.compile(r"(?i)\b(?:https?|file)://[^\s,，。;]+")
_AI_FINANCE_VIOLATION_DRIVE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[/\\][^\s,，。;]*")
_AI_FINANCE_VIOLATION_UNC = re.compile(r"\\\\[^\s,，。;]*")
_AI_FINANCE_VIOLATION_TILDE = re.compile(r"~[/\\][^\s,，。;]*")
_AI_FINANCE_VIOLATION_ABSOLUTE = re.compile(r"(?<![\w.-])/(?:[^\s,，。;\\])+")
_AI_FINANCE_VIOLATION_SLASH_RUN = re.compile(r"[^\s,，。;]*[/\\][^\s,，。;]*")
_AI_FINANCE_VIOLATION_EDGE = "([{\"'.,:;)]}"


def _with_route_options(
    fn: Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]],
    *,
    max_bytes: int,
    allow_empty_body: bool = False,
) -> Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]:
    async def _wrapped(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await fn(body)

    _wrapped.max_body_bytes = int(max_bytes)  # type: ignore[attr-defined]
    _wrapped.body_read_timeout_s = DEFAULT_INTERNAL_BODY_READ_TIMEOUT_S  # type: ignore[attr-defined]
    _wrapped.strict_json_parse = True  # type: ignore[attr-defined]
    _wrapped.allow_empty_body = bool(allow_empty_body)  # type: ignore[attr-defined]
    return _wrapped


def _sign_ai_finance_caller_token(
    identity: Mapping[str, str],
    *,
    admin_secret: str,
    ttl_s: float = 300.0,
) -> str | None:
    """Sign `X-Dalton-Caller-Token` preserving automation caller identity (matching legacy bridge)."""
    if not admin_secret:
        return None
    try:
        from src.dalton.sandbox_caller_identity import sign_caller_token
    except Exception:
        return None
    claims: dict[str, Any] = {
        "user": str(identity.get("user") or "").strip(),
        "workspace": str(identity.get("workspace") or "").strip(),
        "thread": str(identity.get("thread") or "").strip(),
        "run_origin": "automation",
        "tier": str(identity.get("tier") or "external").strip() or "external",
    }
    if identity.get("automation_execution_id"):
        claims["automation_execution_id"] = str(identity["automation_execution_id"]).strip()
    return sign_caller_token(
        claims,
        exp=time.time() + max(60.0, float(ttl_s)),
        admin_token=admin_secret,
    )


def _ai_finance_access() -> Any:
    try:
        from scripts.dalton import ai_finance_access as access
    except ImportError:
        import ai_finance_access as access
    return access


def _ai_finance_signals() -> Any:
    try:
        from scripts.dalton import ai_finance_signals as signals
    except ImportError:
        import ai_finance_signals as signals
    return signals


def _ai_finance_reports() -> Any:
    try:
        from scripts.dalton import ai_finance_reports as reports
    except ImportError:
        import ai_finance_reports as reports
    return reports


def _ai_finance_signal_child_env(
    loaded: Any,
    *,
    host_env_file: Path | None = None,
) -> dict[str, str]:
    """Child environment for the signal CLI."""
    signals = _ai_finance_signals()
    raw_key = read_host_env_file_key(host_env_file, "GEMINI_API_KEY")
    api_key = raw_key or None
    return signals.build_signal_subprocess_env(
        _market_digest_embed_base_env(),
        api_key=api_key,
        embedding_model=loaded.embedding_model,
        embedding_dim=loaded.embedding_dim,
        repo_root=_REPO_ROOT,
    )


def _ai_finance_sentence(code: str) -> str:
    sentences = {
        "not_configured": "AI-finance prepare is not configured.",
        "config_invalid": "AI-finance config is invalid.",
        "invalid_request": "The request is not valid.",
        "unknown_field": "Request keys are not allowed.",
        "clock_disagreement": "The execution clocks do not share one Hong Kong business date.",
        "owner_mismatch": "This batch belongs to another owner.",
        "not_allowed": "This account cannot read the prepared batch.",
        "prepare_failed": "The AI-finance batch could not be prepared.",
        "prepare_rejected": "The AI-finance batch could not be prepared.",
        "read_failed": "The prepared batch could not be read.",
        "hash_mismatch": "The prepared batch failed the hash check.",
        "offset_past_end": "offset is past the end of the prepared text.",
        "path_escape": "The candidate reference is not inside this batch.",
        "not_regular": "The prepared file is not a regular file.",
        "response_exceeds_bound": "The page does not fit in the response bound.",
        "profile_mismatch": "This batch profile is not ai-finance-daily.",
        "not_found": "The prepared batch is not available.",
        "clock_inconsistent": "The saved batch clock could not be read.",
    }
    if code in sentences:
        return sentences[code]
    if isinstance(code, str) and (code.startswith("invalid") or "_failed:" in code):
        return "The AI-finance batch was not prepared."
    return "The prepared batch could not be read."


def _ai_finance_status(payload: Mapping[str, Any]) -> int:
    if payload.get("ok") is True:
        return 200
    code = payload.get("code")
    if not isinstance(code, str):
        return 409
    if code == "clock_disagreement" or code == "unknown_field" or code.startswith("invalid"):
        return 400
    if code in _AI_FINANCE_503:
        return 503
    return 409


def _ai_finance_safe_error(payload: Mapping[str, Any], code: str) -> str:
    error = payload.get("error")
    if isinstance(error, str) and error and len(error) <= 200 and "/" not in error and "\\" not in error:
        folded = error.lower()
        if "secret" not in folded and "token" not in folded and "file:" not in folded:
            return error
    return _ai_finance_sentence(code)


def _ai_finance_unavailable(code: str) -> tuple[int, dict[str, Any]]:
    return _ai_finance_response(
        {"ok": False, "code": code, "error": _ai_finance_sentence(code)},
        failed_code=code,
    )


def _ai_finance_response(payload: object, *, failed_code: str) -> tuple[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        public: dict[str, Any] = {
            "ok": False,
            "code": failed_code,
            "error": _ai_finance_sentence(failed_code),
        }
    elif payload.get("ok") is True:
        public = dict(payload)
        public.pop("path", None)
        public.pop("state_root", None)
    else:
        code = payload.get("code")
        if not isinstance(code, str) or not code or len(code) > 80:
            code = failed_code
        public = {"ok": False, "code": code}
        for key in _AI_FINANCE_ERROR_KEYS:
            if key in {"ok", "code", "error", "text", "content", "body", "path", "state_root"}:
                continue
            if key in payload:
                public[key] = payload[key]
        public["error"] = _ai_finance_safe_error(payload, code)
    try:
        encoded = json.dumps(public, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        public = {
            "ok": False,
            "code": failed_code,
            "error": _ai_finance_sentence(failed_code),
        }
        encoded = json.dumps(public).encode("utf-8")
    if len(encoded) > _AI_FINANCE_RESPONSE_BYTES:
        public = {
            "ok": False,
            "code": "response_exceeds_bound",
            "error": _ai_finance_sentence("response_exceeds_bound"),
        }
    status = _ai_finance_status(public)
    logger.info("ai-finance status=%s code=%s", status, public.get("code"))
    return status, public


def _ai_finance_signals_sentence(code: str) -> str:
    sentences = {
        "not_configured": "AI-finance signals are not configured.",
        "config_invalid": "AI-finance config is invalid.",
        "interpreter_not_configured": "AI-finance signal interpreter is not configured.",
        "invalid_request": "The request is not valid.",
        "unknown_field": "Request keys are not allowed.",
        "signal_failed": "The signal operation did not finish.",
        "signal_timeout": "The signal operation did not finish before the timeout.",
        "batch_not_ready": "The prepared batch is not complete.",
        "bundle_frozen": "This bundle is frozen because ingest has started.",
        "bundle_invalid": "The signal bundle does not match the prepared batch.",
        "bundle_missing": "Save a signal bundle before this action.",
        "compare_required": "Compare this bundle before ingest.",
        "compare_unavailable": "The saved comparison cannot be read.",
        "commit_inconsistent": "The saved signal bundle could not be read.",
        "owner_mismatch": "This batch belongs to another owner.",
        "hash_mismatch": "The prepared batch failed the hash check.",
        "not_found": "The prepared batch is not available.",
        "clock_inconsistent": "The saved batch clock could not be read.",
        "offset_past_end": "offset is past the end of the comparison.",
        "response_exceeds_bound": "The page does not fit in the response bound.",
        "path_escape": "The signal path is not inside this state root.",
        "profile_mismatch": "This batch profile is not ai-finance-daily.",
    }
    if code in sentences:
        return sentences[code]
    if isinstance(code, str) and code.startswith("invalid"):
        return "The request is not valid."
    return "The signal operation did not finish."


def _ai_finance_signals_status(payload: Mapping[str, Any]) -> int:
    if payload.get("ok") is True:
        return 200
    code = payload.get("code")
    if not isinstance(code, str):
        return 409
    if code == "unknown_field" or code.startswith("invalid"):
        return 400
    if code in _AI_FINANCE_SIGNALS_503:
        return 503
    return 409


def _ai_finance_signals_unavailable(code: str) -> tuple[int, dict[str, Any]]:
    return _ai_finance_signals_response(
        {"ok": False, "code": code, "error": _ai_finance_signals_sentence(code)},
        failed_code=code,
    )


def _ai_finance_signals_safe_error(payload: Mapping[str, Any], code: str) -> str:
    error = payload.get("error")
    if isinstance(error, str) and error and len(error) <= 200 and "/" not in error and "\\" not in error:
        folded = error.lower()
        if "secret" not in folded and "token" not in folded and "api_key" not in folded and "file:" not in folded:
            return error
    return _ai_finance_signals_sentence(code)


def _ai_finance_signals_response(payload: object, *, failed_code: str) -> tuple[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        public: dict[str, Any] = {
            "ok": False,
            "code": failed_code,
            "error": _ai_finance_signals_sentence(failed_code),
        }
    elif payload.get("ok") is True:
        action = payload.get("action")
        allowed = _AI_FINANCE_SIGNALS_SUCCESS_KEYS.get(action) if isinstance(action, str) else None
        if allowed is None:
            public = {
                "ok": False,
                "code": failed_code,
                "error": _ai_finance_signals_sentence(failed_code),
            }
        else:
            public = {key: payload[key] for key in allowed if key in payload}
            public["ok"] = True
            public["action"] = action
    else:
        code = payload.get("code")
        if not isinstance(code, str) or not code or len(code) > 80:
            code = failed_code
        public = {"ok": False, "code": code, "error": _ai_finance_signals_safe_error(payload, code)}
        for key in _AI_FINANCE_SIGNALS_ERROR_KEYS:
            if key in payload:
                public[key] = payload[key]
    try:
        encoded = json.dumps(public, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        public = {
            "ok": False,
            "code": failed_code,
            "error": _ai_finance_signals_sentence(failed_code),
        }
        encoded = json.dumps(public).encode("utf-8")
    if len(encoded) > _AI_FINANCE_SIGNALS_RESPONSE_BYTES:
        public = {
            "ok": False,
            "code": "response_exceeds_bound",
            "error": _ai_finance_signals_sentence("response_exceeds_bound"),
        }
    status = _ai_finance_signals_status(public)
    logger.info("ai-finance signals status=%s code=%s", status, public.get("code"))
    return status, public


def _ai_finance_report_sentence(code: str) -> str:
    sentences = {
        "not_configured": "AI-finance reports are not configured.",
        "config_invalid": "AI-finance config is invalid.",
        "invalid_request": "The request is not valid.",
        "unknown_field": "Request keys are not allowed.",
        "report_failed": "The report operation did not finish.",
        "report_timeout": "The report operation did not finish before the timeout.",
        "report_missing": "Save the daily before this action.",
        "report_invalid": "The daily did not pass the report check.",
        "report_too_large": "The card does not fit in the report limit.",
        "report_date_closed": "This business date is outside the allowed report window.",
        "content_conflict": "This batch already has a different daily.",
        "not_ready": "The ingested signal bundle is not ready for a report.",
        "bundle_missing": "Save a signal bundle before this report.",
        "compare_unavailable": "The saved comparison cannot be read.",
        "commit_inconsistent": "The saved report could not be read.",
        "owner_mismatch": "This batch belongs to another owner.",
        "hash_mismatch": "The saved report failed the hash check.",
        "news_mismatch": "The news keys do not match the daily.",
        "seen_incomplete": "The broadcast state was only partly updated. Retry the same commit.",
        "clock_inconsistent": "The saved batch clock could not be read.",
        "not_found": "The prepared batch is not available.",
        "batch_not_ready": "The prepared batch is not complete.",
        "offset_past_end": "offset is past the end of the daily.",
        "response_exceeds_bound": "The page does not fit in the response bound.",
        "path_escape": "The report path is not inside this state root.",
        "profile_mismatch": "This batch profile is not ai-finance-daily.",
    }
    if code in sentences:
        return sentences[code]
    if isinstance(code, str) and code.startswith("invalid"):
        return "The request is not valid."
    return "The report operation did not finish."


def _ai_finance_report_status(payload: Mapping[str, Any]) -> int:
    if payload.get("ok") is True:
        return 200
    code = payload.get("code")
    if not isinstance(code, str):
        return 409
    if code == "unknown_field" or code.startswith("invalid"):
        return 400
    if code in _AI_FINANCE_REPORT_503:
        return 503
    return 409


def _ai_finance_report_unavailable(code: str) -> tuple[int, dict[str, Any]]:
    return _ai_finance_report_response(
        {"ok": False, "code": code, "error": _ai_finance_report_sentence(code)},
        failed_code=code,
    )


def _ai_finance_violation_repo(token: str) -> bool:
    if len(token) > 201 or token.count("/") != 1 or "\\" in token:
        return False
    owner, repo = token.split("/", 1)
    if owner in {".", ".."} or repo in {".", ".."}:
        return False
    if not re.fullmatch(r"[\w.-]{1,100}", owner) or not re.fullmatch(r"[\w.-]{1,100}", repo):
        return False
    return bool(re.search(r"[A-Za-z0-9]", owner) and re.search(r"[A-Za-z0-9]", repo))


def _ai_finance_keep_violation_repo(match: re.Match[str]) -> str:
    token = match.group(0).strip(_AI_FINANCE_VIOLATION_EDGE)
    if _ai_finance_violation_repo(token):
        return token
    return " "


def _ai_finance_clip_violation(text: str) -> str:
    if len(text) <= 180:
        return text
    clipped = text[:180]
    if " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.strip()


def _ai_finance_violation_residue_unsafe(text: str) -> bool:
    if "~/" in text or "~\\" in text or _AI_FINANCE_VIOLATION_CREDENTIAL.search(text):
        return True
    residue = _AI_FINANCE_VIOLATION_SLASH_RUN.sub(
        lambda match: " " if _ai_finance_violation_repo(match.group(0).strip(_AI_FINANCE_VIOLATION_EDGE)) else match.group(0),
        text,
    )
    return "/" in residue or "\\" in residue


def _ai_finance_report_violation(text: str) -> str:
    cleaned = _AI_FINANCE_VIOLATION_CREDENTIAL.sub(" ", text)
    cleaned = _AI_FINANCE_VIOLATION_URL.sub(" ", cleaned)
    cleaned = _AI_FINANCE_VIOLATION_DRIVE.sub(" ", cleaned)
    cleaned = _AI_FINANCE_VIOLATION_UNC.sub(" ", cleaned)
    cleaned = _AI_FINANCE_VIOLATION_TILDE.sub(" ", cleaned)
    cleaned = _AI_FINANCE_VIOLATION_ABSOLUTE.sub(" ", cleaned)
    cleaned = _AI_FINANCE_VIOLATION_SLASH_RUN.sub(_ai_finance_keep_violation_repo, cleaned)
    cleaned = _ai_finance_clip_violation(re.sub(r"\s+", " ", cleaned).strip())
    cleaned = _AI_FINANCE_VIOLATION_SLASH_RUN.sub(_ai_finance_keep_violation_repo, cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 180:
        cleaned = _ai_finance_clip_violation(cleaned)
    if not cleaned or _ai_finance_violation_residue_unsafe(cleaned):
        return ""
    return cleaned[:180]


def _ai_finance_report_violations(payload: Mapping[str, Any]) -> list[str]:
    raw = payload.get("violations")
    if not isinstance(raw, list):
        return []
    safe: list[str] = []
    for item in raw[:8]:
        if not isinstance(item, str):
            continue
        cleaned = _ai_finance_report_violation(item)
        if cleaned:
            safe.append(cleaned)
    return safe


def _ai_finance_report_safe_error(payload: Mapping[str, Any], code: str) -> str:
    error = payload.get("error")
    if isinstance(error, str) and error and len(error) <= 200 and "/" not in error and "\\" not in error:
        folded = error.lower()
        if "secret" not in folded and "token" not in folded and "api_key" not in folded and "file:" not in folded:
            return error
    return _ai_finance_report_sentence(code)


def _ai_finance_report_response(payload: object, *, failed_code: str) -> tuple[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        public: dict[str, Any] = {
            "ok": False,
            "code": failed_code,
            "error": _ai_finance_report_sentence(failed_code),
        }
    elif payload.get("ok") is True:
        action = payload.get("action")
        if action not in {"save", "get", "commit_seen"}:
            public = {
                "ok": False,
                "code": failed_code,
                "error": _ai_finance_report_sentence(failed_code),
            }
        else:
            public = {key: payload[key] for key in _AI_FINANCE_REPORT_SUCCESS_KEYS if key in payload}
            public["ok"] = True
            public["action"] = action
    else:
        code = payload.get("code")
        if not isinstance(code, str) or not code or len(code) > 80:
            code = failed_code
        public = {"ok": False, "code": code, "error": _ai_finance_report_safe_error(payload, code)}
        for key in _AI_FINANCE_REPORT_ERROR_KEYS:
            if key not in payload:
                continue
            if key == "violation_count":
                count = payload[key]
                if isinstance(count, int) and not isinstance(count, bool) and 0 <= count <= 100:
                    public[key] = count
                continue
            public[key] = payload[key]
        if code == "report_invalid":
            violations = _ai_finance_report_violations(payload)
            if violations:
                public["violations"] = violations
    try:
        encoded = json.dumps(public, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        public = {
            "ok": False,
            "code": failed_code,
            "error": _ai_finance_report_sentence(failed_code),
        }
        encoded = json.dumps(public).encode("utf-8")
    if len(encoded) > _AI_FINANCE_REPORT_RESPONSE_BYTES:
        public = {
            "ok": False,
            "code": "response_exceeds_bound",
            "error": _ai_finance_report_sentence("response_exceeds_bound"),
        }
    status = _ai_finance_report_status(public)
    logger.info("ai-finance report status=%s code=%s", status, public.get("code"))
    return status, public


class AiFinanceInternalRoutes:
    """Thin HTTP adapter mounting the 5 `/internal/ai-finance/*` routes on research-host."""

    def __init__(
        self,
        *,
        registry: ConnectorRegistry,
        profile: DeploymentProfile | None = None,
        cutover_environ: Mapping[str, str] | None = None,
        admin_token: str = "",
        host_env_file: Path | None = None,
    ) -> None:
        self._registry = registry
        self._profile = profile
        self._cutover_env: Mapping[str, str] | None = (
            dict(cutover_environ) if cutover_environ is not None else None
        )
        self._admin_token: str = str(admin_token or "").strip()
        self._host_env_file: Path | None = (
            Path(host_env_file).expanduser().resolve() if host_env_file is not None else None
        )

    @staticmethod
    def _config_path() -> Path | None:
        raw_cfg = os.environ.get("DALTON_AI_FINANCE_CONFIG", "").strip()
        return Path(raw_cfg).expanduser() if raw_cfg else None

    def _signing_admin_secret(self) -> str:
        return (
            self._admin_token
            or os.environ.get("DALTON_RESEARCH_ADMIN_TOKEN", "").strip()
            or os.environ.get("DALTON_BRIDGE_ADMIN_TOKEN", "").strip()
        )

    def _resolve_cutover_state_value(self) -> str:
        try:
            return resolve_connector_cutover_state(
                profile=self._profile,
                environ=self._cutover_env,
            ).value
        except Exception:
            return ConnectorCutoverState.CUTOVER_MODE_CONFLICT.value

    def _build_in_process_transport(
        self,
        loop: asyncio.AbstractEventLoop,
        token_identity: Mapping[str, str],
        *,
        controlled_probe: bool = False,
    ) -> Any:
        """Build a sync transport callback reusing research-host's canonical connector dispatcher."""
        access = _ai_finance_access()
        identity_snapshot = {str(k): str(v) for k, v in token_identity.items()}

        async def _call_in_process_alphaengine(
            params: dict[str, Any],
            timeout_s: float,
        ) -> dict[str, Any]:
            req_id = uuid.uuid4().hex
            dispatcher = self._registry.connector_tool_dispatcher
            if dispatcher is None:
                return {"error": {"message": "dispatcher_unavailable"}}
            tool_name = str(params.get("name") or "")
            call_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            fwd_headers: dict[str, str] = {
                "x-dalton-request-timeout-ms": str(max(50, int(round(float(timeout_s) * 1000)))),
            }
            caller_tok = _sign_ai_finance_caller_token(
                identity_snapshot,
                admin_secret=self._signing_admin_secret(),
                ttl_s=max(120.0, float(timeout_s) + 60.0),
            )
            if caller_tok:
                fwd_headers["x-dalton-caller-token"] = caller_tok
                fwd_headers["x-dalton-caller-scope"] = "per-request"
            _status, envelope = await dispatcher(
                "alphaengine",
                tool_name=tool_name,
                arguments=dict(call_args),
                req_id=req_id,
                caller=None,
                caller_headers=fwd_headers,
                is_probe=controlled_probe,
            )
            return envelope if isinstance(envelope, dict) else {"error": {"message": "invalid_jsonrpc"}}

        def transport(tool: str, arguments: dict[str, Any], timeout: float = 150) -> dict[str, Any]:
            cutover_state = self._resolve_cutover_state_value()
            if cutover_state == ConnectorCutoverState.CUTOVER_MODE_CONFLICT.value:
                raise access.AeCallError("cutover_mode_conflict")

            def submit(params: dict[str, Any]) -> Any:
                return asyncio.run_coroutine_threadsafe(
                    _call_in_process_alphaengine(params, float(timeout)),
                    loop,
                )

            return access.run_research_call(
                submit=submit,
                tool=tool,
                arguments=arguments,
                timeout=float(timeout),
                use_dedicated_connector=True,
            )

        return transport

    async def handle_prepare(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/ai-finance/prepare`."""
        access = _ai_finance_access()
        parsed = access.parse_prepare_request(body)
        if parsed.get("ok") is not True:
            return _ai_finance_response(parsed, failed_code="invalid_request")
        configured = access.configured_owner_user_id()
        if configured is None:
            return _ai_finance_unavailable("not_configured")
        if parsed["owner_user_id"] != configured or parsed["user_id"] != configured:
            return _ai_finance_response(
                {
                    "ok": False,
                    "code": "owner_mismatch",
                    "error": "This batch belongs to another owner.",
                },
                failed_code="owner_mismatch",
            )
        config_path = self._config_path()
        if not isinstance(config_path, Path):
            return _ai_finance_unavailable("not_configured")
        try:
            loaded = await asyncio.to_thread(access.load_operator_config, config_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("ai-finance prepare config failed: %s", type(exc).__name__)
            return _ai_finance_unavailable("config_invalid")

        loop = asyncio.get_running_loop()
        req_caller = CURRENT_CALLER_IDENTITY.get()
        verified_tier = (
            req_caller.tier if (req_caller is not None and req_caller.verified) else "external"
        )
        token_identity: dict[str, str] = {
            "user": str(parsed["user_id"]),
            "workspace": str(parsed["workspace_id"]),
            "thread": str(parsed["thread_id"]),
            "tier": verified_tier,
            "automation_execution_id": str(parsed["execution_id"]),
        }
        try:
            result = await asyncio.to_thread(
                access.prepare_ai_finance_batch,
                state_root=loaded.state_root,
                scheduled_at=parsed["scheduled_at"],
                started_at=parsed["started_at"],
                execution_id=parsed["execution_id"],
                owner_user_id=parsed["owner_user_id"],
                transport=self._build_in_process_transport(loop, token_identity, controlled_probe=False),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("ai-finance prepare failed: %s", type(exc).__name__)
            return _ai_finance_unavailable("prepare_failed")
        return _ai_finance_response(result, failed_code="prepare_failed")

    async def handle_prepare_probe(
        self,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Controlled, non-mutating readiness probe for `POST /internal/ai-finance/prepare-probe`."""
        _ = body
        access = _ai_finance_access()
        configured = access.configured_owner_user_id()
        if configured is None:
            return _ai_finance_unavailable("not_configured")
        config_path = self._config_path()
        if not isinstance(config_path, Path):
            return _ai_finance_unavailable("not_configured")
        try:
            await asyncio.to_thread(access.load_operator_config, config_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("ai-finance prepare-probe config failed: %s", type(exc).__name__)
            return _ai_finance_unavailable("config_invalid")

        cutover_state = self._resolve_cutover_state_value()
        if cutover_state == ConnectorCutoverState.CUTOVER_MODE_CONFLICT.value:
            return 503, {
                "ok": False,
                "probe": True,
                "code": "cutover_mode_conflict",
                "cutover_state": cutover_state,
                "error": "AI-finance callback blocked by cutover_mode_conflict.",
            }
        transport_target = "research_host_8951"
        loop = asyncio.get_running_loop()
        probe_identity: dict[str, str] = {
            "user": configured,
            "workspace": "ops-controlled-probe",
            "thread": "ops-controlled-probe",
            "tier": "internal",
        }
        transport = self._build_in_process_transport(loop, probe_identity, controlled_probe=True)
        try:
            auth_status = await asyncio.to_thread(
                transport, "auth_status", {"read_only": True}, 15.0
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_code = getattr(exc, "code", None) or "prepare_probe_failed"
            logger.warning(
                "ai-finance prepare-probe callback failed: %s (%s)",
                type(exc).__name__,
                err_code,
            )
            return 503, {
                "ok": False,
                "probe": True,
                "code": str(err_code),
                "config_loaded": True,
                "cutover_state": cutover_state,
                "transport_target": transport_target,
                "error": f"AI-finance AlphaEngine callback failed ({err_code}).",
            }
        return 200, {
            "ok": True,
            "code": "ok",
            "probe": True,
            "config_loaded": True,
            "cutover_state": cutover_state,
            "transport_target": transport_target,
            "auth_status": auth_status,
        }

    async def handle_read(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/ai-finance/read`."""
        access = _ai_finance_access()
        parsed = access.parse_read_request(body)
        if parsed.get("ok") is not True:
            return _ai_finance_response(parsed, failed_code="invalid_request")
        configured = access.configured_owner_user_id()
        if configured is None:
            return _ai_finance_unavailable("not_configured")
        if parsed["owner_user_id"] != configured:
            return _ai_finance_response(
                {
                    "ok": False,
                    "code": "not_allowed",
                    "error": "This account cannot read the prepared batch.",
                },
                failed_code="not_allowed",
            )
        config_path = self._config_path()
        if not isinstance(config_path, Path):
            return _ai_finance_unavailable("not_configured")
        try:
            loaded = await asyncio.to_thread(access.load_operator_config, config_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("ai-finance read config failed: %s", type(exc).__name__)
            return _ai_finance_unavailable("config_invalid")
        try:
            result = await asyncio.to_thread(
                access.read_ai_finance_page,
                loaded.state_root,
                body,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("ai-finance read failed: %s", type(exc).__name__)
            return _ai_finance_unavailable("read_failed")
        return _ai_finance_response(result, failed_code="read_failed")

    async def handle_signals(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/ai-finance/signals`."""
        signals = _ai_finance_signals()
        access = _ai_finance_access()
        parsed = signals.parse_signal_request(body)
        if parsed.get("ok") is not True:
            return _ai_finance_signals_response(parsed, failed_code="invalid_request")
        configured = access.configured_owner_user_id()
        if configured is None:
            return _ai_finance_signals_unavailable("not_configured")
        if parsed["owner_user_id"] != configured or parsed["user_id"] != configured:
            return _ai_finance_signals_response(
                {
                    "ok": False,
                    "code": "owner_mismatch",
                    "error": "This batch belongs to another owner.",
                },
                failed_code="owner_mismatch",
            )
        config_path = self._config_path()
        if not isinstance(config_path, Path):
            return _ai_finance_signals_unavailable("not_configured")
        try:
            loaded = await asyncio.to_thread(access.load_operator_config, config_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("ai-finance signals config failed: %s", type(exc).__name__)
            return _ai_finance_signals_unavailable("config_invalid")
        action = str(parsed["action"])
        child_env = None
        if action in {"compare", "ingest", "stats"}:
            try:
                # Reads the host file, so keep it off the event loop.
                child_env = await asyncio.to_thread(
                    _ai_finance_signal_child_env,
                    loaded,
                    host_env_file=self._host_env_file,
                )
            except Exception as exc:
                logger.warning("ai-finance signals env failed: %s", type(exc).__name__)
                return _ai_finance_signals_unavailable("config_invalid")
        cancelled = threading.Event()
        spawned: list[int] = []

        def on_spawn(pid: int) -> None:
            spawned.append(pid)
            if cancelled.is_set():
                signals.kill_owned_group(pid)

        def stop_child() -> None:
            cancelled.set()
            if spawned:
                signals.kill_owned_group(spawned[-1])

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    signals.execute_signal,
                    parsed,
                    state_root=loaded.state_root,
                    python_executable=loaded.python_executable,
                    embedding_model=loaded.embedding_model,
                    embedding_dim=loaded.embedding_dim,
                    child_env=child_env,
                    on_spawn=on_spawn,
                    cancelled=cancelled,
                ),
                timeout=signals.operation_timeout_seconds(action),
            )
        except asyncio.CancelledError:
            stop_child()
            raise
        except TimeoutError:
            stop_child()
            return _ai_finance_signals_unavailable("signal_timeout")
        except Exception as exc:
            logger.warning("ai-finance signals failed: %s", type(exc).__name__)
            return _ai_finance_signals_unavailable("signal_failed")
        return _ai_finance_signals_response(result, failed_code="signal_failed")

    async def handle_report(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/ai-finance/report`."""
        reports = _ai_finance_reports()
        access = _ai_finance_access()
        parsed = reports.parse_report_request(body)
        if parsed.get("ok") is not True:
            return _ai_finance_report_response(parsed, failed_code="invalid_request")
        configured = access.configured_owner_user_id()
        if configured is None:
            return _ai_finance_report_unavailable("not_configured")
        if parsed["owner_user_id"] != configured or parsed["user_id"] != configured:
            return _ai_finance_report_response(
                {
                    "ok": False,
                    "code": "owner_mismatch",
                    "error": "This batch belongs to another owner.",
                },
                failed_code="owner_mismatch",
            )
        config_path = self._config_path()
        if not isinstance(config_path, Path):
            return _ai_finance_report_unavailable("not_configured")
        try:
            loaded = await asyncio.to_thread(access.load_operator_config, config_path)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("ai-finance report config failed: %s", type(exc).__name__)
            return _ai_finance_report_unavailable("config_invalid")
        action = str(parsed["action"])
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    reports.execute_report,
                    parsed,
                    state_root=loaded.state_root,
                ),
                timeout=reports.operation_timeout_seconds(action),
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            return _ai_finance_report_unavailable("report_timeout")
        except Exception as exc:
            logger.warning("ai-finance report failed: %s", type(exc).__name__)
            return _ai_finance_report_unavailable("report_failed")
        return _ai_finance_report_response(result, failed_code="report_failed")

    def register_internal_routes(self, registry: ConnectorRegistry) -> None:
        registry.register_internal_route(
            "POST",
            "ai-finance/prepare",
            CapabilityId.FUND_AUTOMATIONS,
            _with_route_options(self.handle_prepare, max_bytes=DEFAULT_INTERNAL_REQUEST_BYTES),
        )
        registry.register_internal_route(
            "POST",
            "ai-finance/prepare-probe",
            CapabilityId.FUND_AUTOMATIONS,
            _with_route_options(
                self.handle_prepare_probe,
                max_bytes=DEFAULT_INTERNAL_REQUEST_BYTES,
                allow_empty_body=True,
            ),
        )
        registry.register_internal_route(
            "POST",
            "ai-finance/read",
            CapabilityId.FUND_AUTOMATIONS,
            _with_route_options(self.handle_read, max_bytes=DEFAULT_INTERNAL_REQUEST_BYTES),
        )
        registry.register_internal_route(
            "POST",
            "ai-finance/signals",
            CapabilityId.FUND_AUTOMATIONS,
            _with_route_options(self.handle_signals, max_bytes=AI_FINANCE_SIGNALS_REQUEST_BYTES),
        )
        registry.register_internal_route(
            "POST",
            "ai-finance/report",
            CapabilityId.FUND_AUTOMATIONS,
            _with_route_options(self.handle_report, max_bytes=AI_FINANCE_REPORT_REQUEST_BYTES),
        )


__all__ = [
    "AI_FINANCE_REPORT_REQUEST_BYTES",
    "AI_FINANCE_SIGNALS_REQUEST_BYTES",
    "AiFinanceInternalRoutes",
    "DEFAULT_INTERNAL_REQUEST_BYTES",
]
