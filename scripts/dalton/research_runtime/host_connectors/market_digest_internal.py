"""Market-digest internal admin routes for `dalton-research-host` (Everflow-only, excluded from Core).

Migrates the 6 `/internal/market-digest/*` admin routes from `researchdata_bridge.py`
with identical request validation, 1 MiB / 256 KiB request body caps, error codes,
response sanitization, and payload size bounds, reusing `scripts/dalton/market_digest_*`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any
import uuid

from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.app import DEFAULT_INTERNAL_BODY_READ_TIMEOUT_S
from src.dalton.research_host.connector_registry import ConnectorRegistry

logger = logging.getLogger("dalton-research-host.market-digest")

DEFAULT_INTERNAL_REQUEST_BYTES = 256 * 1024  # 256 KiB
MARKET_DIGEST_OUTPUT_SAVE_REQUEST_BYTES = 1024 * 1024  # 1 MiB (save route only)

_PREPARE_DROP = object()
_PREPARE_REQUEST_KEYS = frozenset({"period", "automation_execution_id"})
_PREPARE_REQUEST_V2_KEYS = frozenset(
    {"schema_version", "period", "automation_execution_id", "mail_bundle"}
)
_PREPARE_REQUEST_V2_REUSE_KEYS = frozenset(
    {"schema_version", "period", "automation_execution_id", "reuse_only"}
)
_PREPARE_REQUEST_V2_SHADOW_FAILED_KEYS = frozenset(
    {"schema_version", "period", "automation_execution_id", "shadow_failure"}
)
_PREPARE_SHADOW_FAILURE_KEYS = frozenset({"ingest_backend", "reason"})
_GMAIL_PROD_SHADOW_BACKENDS = frozenset({"shadow_compare", "shadow_compare_user_only"})
_PREPARE_MAIL_BUNDLE_KEYS = frozenset(
    {
        "mode",
        "run_mode",
        "production_source",
        "shadow_source",
        "ingest_backend",
        "mail_exchange_handle",
        "user_mailbox",
        "public_mailbox",
    }
)
_PREPARE_MAIL_MODES = frozenset({"dual_feishu", "user_only", "public_only"})
_PREPARE_MAIL_RUN_MODES = frozenset({"shadow", "production"})
_PREPARE_MAIL_BACKENDS = frozenset(
    {
        "shadow_compare",
        "shadow_compare_user_only",
        "feishu_user_only",
        "feishu_user_prod_plus_public_shadow",
        "feishu_mail",
        "legacy_gws_plus_feishu_public",
    }
)
_PREPARE_MAIL_PROD_SOURCES = frozenset(
    {
        "legacy_gws",
        "feishu_user_only",
        "feishu_mail",
        "legacy_gws_plus_feishu_public",
    }
)
_PREPARE_MAIL_SHADOW_SOURCES = frozenset({"dual_feishu", "user_only", "public_only"})
_USER_MAILBOX_KEYS = frozenset(
    {
        "access_token",
        "expires_at",
        "mailbox_id",
        "auth_epoch",
        "token_generation",
        "provider_account_id",
    }
)
_PUBLIC_MAILBOX_KEYS = frozenset({"tenant_access_token", "expires_at", "mailbox_id"})

_BOUND_READ_KEYS = frozenset(
    {
        "period",
        "date",
        "offset",
        "max_chars",
        "automation_execution_id",
    }
)
_PREPARE_PUBLIC_KEYS = (
    "schema",
    "ok",
    "usable",
    "preparation_status",
    "reason",
    "period",
    "started_hkt_date",
    "authoritative_date",
    "execution_id",
    "digest_outcome",
    "digest_invoked",
    "tmtb_invoked",
    "reused",
    "emails_count",
    "priority_senders",
    "funda",
    "image_backlog",
    "tmtb",
    "hashes",
    "batch_id",
    "automation_execution_id",
)
_MARKET_DIGEST_DOCUMENT_KEYS = (
    "text",
    "emails",
    "tmtb_docs",
    "pending_snippets",
    "body",
    "content",
)
_MARKET_DIGEST_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MARKET_DIGEST_BAD_REQUEST = frozenset(
    {
        "invalid_request",
        "unknown_field",
        "invalid_period",
        "invalid_date",
        "invalid_offset",
        "invalid_max_chars",
        "invalid_automation_execution",
    }
)
_MARKET_DIGEST_UNAVAILABLE = frozenset(
    {
        "not_configured",
        "config_invalid",
        "read_failed",
        "prepare_failed",
    }
)

_OUTPUT_RESPONSE_BYTES = 1024 * 1024
_OUTPUT_FINALIZE_RESPONSE_BYTES = 128 * 1024
_OUTPUT_BODY_BYTES = 128 * 1024
_EMBED_CHILD_TIMEOUT_S = 75.0
_EMBED_DEADLINE_S = 300.0
_EMBED_BATCH_SIZE = 100
_EMBED_CHUNK_CHARS = 3000
_EMBED_STDOUT_BYTES = 8 * 1024 * 1024
_EMBED_STDERR_BYTES = 0
_OUTPUT_BRIDGE = "_bridge_http"
_OUTPUT_GET_KEYS = frozenset({"period", "automation_execution_id"})
_OUTPUT_SAVE_KEYS = frozenset({"period", "automation_execution_id", "markdown"})
_OUTPUT_FINALIZE_KEYS = frozenset({"period", "automation_execution_id", "body_sha256"})
_OUTPUT_PUBLIC_KEYS = (
    "ok",
    "code",
    "reused",
    "report_run_id",
    "period",
    "date",
    "automation_execution_id",
    "prepared_execution_id",
    "body_sha256",
    "input_sha256",
    "byte_count",
    "section_count",
    "source_line_count",
    "archive_status",
    "embedding_status",
    "index_status",
    "chunk_count",
    "archive",
    "embedding",
    "index",
)
_OUTPUT_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,127}$")
_OUTPUT_NOT_CONFIGURED = "Market-digest output is not configured."
_OUTPUT_CONFIG_INVALID = "Market-digest output config is invalid."
_OUTPUT_ROOT_MISMATCH = "Market-digest output config does not match the read state root."
_OUTPUT_EMBED_MISSING = "Market-digest embedding is not configured."
_OUTPUT_FAILED = "The market-digest output could not be completed."

_SCRIPTS_DALTON_DIR = Path(__file__).resolve().parents[2]


class _EmbedError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)


def _with_max_body_bytes(
    fn: Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]],
    max_bytes: int,
) -> Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]:
    async def _wrapped(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await fn(body)

    _wrapped.max_body_bytes = int(max_bytes)  # type: ignore[attr-defined]
    _wrapped.body_read_timeout_s = DEFAULT_INTERNAL_BODY_READ_TIMEOUT_S  # type: ignore[attr-defined]
    _wrapped.strict_json_parse = True  # type: ignore[attr-defined]
    _wrapped.allow_empty_body = False  # type: ignore[attr-defined]
    return _wrapped


def _market_digest_code(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        return ""
    if all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in value):
        return value
    return ""


def _market_digest_unavailable(code: str, error: str) -> tuple[int, dict[str, Any]]:
    return 503, {"ok": False, "code": code, "error": error}


def _market_digest_http_status(result: Mapping[str, Any]) -> int:
    if result.get("ok") is True:
        return 200
    code = result.get("code")
    if code == "integration_epoch_revoked":
        return 403
    if code in _MARKET_DIGEST_BAD_REQUEST:
        return 400
    if code in _MARKET_DIGEST_UNAVAILABLE:
        return 503
    return 409


def _log_market_digest_read(status: int, payload: Mapping[str, Any]) -> None:
    logger.info(
        "market-digest read status=%s code=%s",
        status,
        _market_digest_code(payload.get("code")) or "-",
    )


def _log_market_digest_prepare(status: int, payload: Mapping[str, Any]) -> None:
    code = _market_digest_code(payload.get("code")) or _market_digest_code(
        payload.get("preparation_status")
    )
    logger.info("market-digest prepare status=%s code=%s", status, code or "-")


def _log_market_digest_output(action: str, status: int, payload: Mapping[str, Any]) -> None:
    label = action if action in {"get", "save", "finalize"} else "-"
    logger.info(
        "market-digest output action=%s status=%s code=%s",
        label,
        status,
        _market_digest_code(payload.get("code")) or "-",
    )


def _market_digest_reject(status: int, code: str, error: str) -> tuple[int, dict[str, Any]]:
    return status, {"ok": False, "code": code, "error": error}


def _canonical_automation_execution_id(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except (TypeError, ValueError, AttributeError):
        return None
    if str(parsed) != value:
        return None
    return value


def _market_digest_iso_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) != 10:
        return None
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    if parsed.strftime("%Y-%m-%d") != text:
        return None
    return text


def _market_digest_pathlike(value: str) -> bool:
    folded = value.lower()
    if value.startswith(("/", "~", "\\")) or "\\" in value or "file:" in folded:
        return True
    return any(
        needle in folded
        for needle in ("/users/", "/home/", "/var/", "/tmp/", "/private/", "/opt/")
    )


def _validate_prepare_shadow_failure(
    raw: object,
) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
    if not isinstance(raw, dict):
        return None, _market_digest_reject(
            400, "invalid_shadow_failure", "shadow_failure must be an object."
        )
    extra = set(raw) - _PREPARE_SHADOW_FAILURE_KEYS
    if extra:
        return None, _market_digest_reject(
            400, "unknown_field", "shadow_failure contains disallowed keys."
        )
    if set(raw) != _PREPARE_SHADOW_FAILURE_KEYS:
        return None, _market_digest_reject(
            400, "invalid_shadow_failure", "shadow_failure is missing required keys."
        )
    ingest_backend = raw.get("ingest_backend")
    reason = raw.get("reason")
    if ingest_backend not in _GMAIL_PROD_SHADOW_BACKENDS:
        return None, _market_digest_reject(
            400,
            "invalid_shadow_failure",
            "shadow_failure.ingest_backend must be a Gmail-production shadow mode.",
        )
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or len(reason.strip()) > 200
        or any(ord(ch) < 32 for ch in reason)
    ):
        return None, _market_digest_reject(
            400,
            "invalid_shadow_failure",
            "shadow_failure.reason must be a safe non-empty string.",
        )
    return {"ingest_backend": ingest_backend, "reason": reason.strip()}, None


def _validate_prepare_mail_bundle(
    raw: object,
) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
    if not isinstance(raw, dict):
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "mail_bundle must be an object."
        )
    extra = set(raw) - _PREPARE_MAIL_BUNDLE_KEYS
    if extra:
        return None, _market_digest_reject(
            400, "unknown_field", "mail_bundle contains disallowed keys."
        )
    if set(raw) != _PREPARE_MAIL_BUNDLE_KEYS:
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "mail_bundle is missing required keys."
        )
    mode = raw.get("mode")
    run_mode = raw.get("run_mode")
    ingest_backend = raw.get("ingest_backend")
    production_source = raw.get("production_source")
    shadow_source = raw.get("shadow_source")
    handle = raw.get("mail_exchange_handle")
    if mode not in _PREPARE_MAIL_MODES:
        return None, _market_digest_reject(400, "invalid_mail_bundle", "Invalid mail_bundle.mode.")
    if run_mode not in _PREPARE_MAIL_RUN_MODES:
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "Invalid mail_bundle.run_mode."
        )
    if ingest_backend not in _PREPARE_MAIL_BACKENDS:
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "Invalid mail_bundle.ingest_backend."
        )
    if production_source not in _PREPARE_MAIL_PROD_SOURCES:
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "Invalid mail_bundle.production_source."
        )
    if shadow_source is not None and shadow_source not in _PREPARE_MAIL_SHADOW_SOURCES:
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "Invalid mail_bundle.shadow_source."
        )
    if not isinstance(handle, str) or not handle.strip():
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "mail_exchange_handle is required."
        )

    user_mb = raw.get("user_mailbox")
    pub_mb = raw.get("public_mailbox")
    if mode in ("dual_feishu", "user_only"):
        if not isinstance(user_mb, dict) or (set(user_mb) - _USER_MAILBOX_KEYS):
            return None, _market_digest_reject(400, "invalid_mail_bundle", "Invalid user_mailbox.")
        if (
            not isinstance(user_mb.get("access_token"), str)
            or not user_mb["access_token"].strip()
            or not isinstance(user_mb.get("expires_at"), (int, float))
            or isinstance(user_mb.get("expires_at"), bool)
            or str(user_mb.get("mailbox_id") or "me") != "me"
        ):
            return None, _market_digest_reject(
                400, "invalid_mail_bundle", "Invalid user_mailbox fields."
            )
    elif user_mb is not None:
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "user_mailbox must be null in public_only mode."
        )

    if mode in ("dual_feishu", "public_only"):
        if not isinstance(pub_mb, dict) or (set(pub_mb) - _PUBLIC_MAILBOX_KEYS):
            return None, _market_digest_reject(
                400, "invalid_mail_bundle", "Invalid public_mailbox."
            )
        if (
            not isinstance(pub_mb.get("tenant_access_token"), str)
            or not pub_mb["tenant_access_token"].strip()
            or not isinstance(pub_mb.get("expires_at"), (int, float))
            or isinstance(pub_mb.get("expires_at"), bool)
            or not isinstance(pub_mb.get("mailbox_id"), str)
            or "@" not in pub_mb["mailbox_id"]
        ):
            return None, _market_digest_reject(
                400, "invalid_mail_bundle", "Invalid public_mailbox fields."
            )
    elif pub_mb is not None:
        return None, _market_digest_reject(
            400, "invalid_mail_bundle", "public_mailbox must be null in user_only mode."
        )

    return dict(raw), None


def _clean_prepare_value(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        if len(value) > 200 or _market_digest_pathlike(value):
            return _PREPARE_DROP
        return value
    if isinstance(value, list):
        cleaned_items = []
        for item in value:
            cleaned = _clean_prepare_value(item)
            if cleaned is _PREPARE_DROP:
                return _PREPARE_DROP
            cleaned_items.append(cleaned)
        return cleaned_items
    if isinstance(value, dict):
        cleaned_map: dict[str, Any] = {}
        for key, item in value.items():
            if (
                not isinstance(key, str)
                or not key
                or len(key) > 80
                or _market_digest_pathlike(key)
            ):
                continue
            cleaned = _clean_prepare_value(item)
            if cleaned is _PREPARE_DROP:
                continue
            cleaned_map[key] = cleaned
        return cleaned_map
    return _PREPARE_DROP


def _sanitize_prepare_result(result: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for key in _PREPARE_PUBLIC_KEYS:
        if key not in result:
            continue
        value = _clean_prepare_value(result[key])
        if value is _PREPARE_DROP:
            continue
        cleaned[key] = value
    return cleaned


def _market_digest_prepare_response(result: object) -> tuple[int, dict[str, Any]]:
    if not isinstance(result, dict):
        return _market_digest_unavailable(
            "prepare_failed",
            "The market-digest batch could not be prepared.",
        )
    payload = _sanitize_prepare_result(result)
    try:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return _market_digest_unavailable(
            "prepare_failed",
            "The market-digest batch could not be prepared.",
        )
    if len(encoded) > 128 * 1024:
        return _market_digest_reject(
            409,
            "response_exceeds_bound",
            "The prepare result does not fit in the response bound.",
        )
    return 200, payload


def _load_market_digest_prepare_config(config_path: Path) -> Any:
    try:
        from scripts.dalton.market_digest_inputs import load_prepare_config
    except ImportError:
        from market_digest_inputs import load_prepare_config
    return load_prepare_config(config_path=config_path)


def _host_gemini_env_builder(host_env_file: Path | None) -> Any:
    """Env builder for digest children that adds GEMINI_API_KEY from the host file.

    The key stays out of the research host's own environment (wiki ingest reads it
    there), so the children that need it get it here instead.
    """
    key = read_host_env_file_key(host_env_file, "GEMINI_API_KEY")
    build = _bridge_subprocess_env().build_nonarchive_subprocess_env

    def _builder(base_env: Any = None, *, extra_env: Any = None, **kwargs: Any) -> dict[str, str]:
        merged = dict(extra_env or {})
        if key:
            merged.setdefault("GEMINI_API_KEY", key)
        return build(base_env, extra_env=merged or None, **kwargs)

    return _builder


def _call_prepare_execution_inputs(
    config: Any,
    period: str,
    execution_id: str,
    *,
    mail_bundle: dict[str, Any] | None = None,
    backend_base_url: str = "",
    admin_token: str = "",
    reuse_only: bool = False,
    host_env_file: Path | None = None,
) -> dict[str, Any]:
    try:
        from scripts.dalton.market_digest_inputs import prepare_execution_inputs
    except ImportError:
        from market_digest_inputs import prepare_execution_inputs
    env_builder = _host_gemini_env_builder(host_env_file)
    if reuse_only:
        return prepare_execution_inputs(
            config, period, execution_id, reuse_only=True, env_builder=env_builder
        )
    if mail_bundle is None:
        return prepare_execution_inputs(config, period, execution_id, env_builder=env_builder)
    return prepare_execution_inputs(
        config,
        period,
        execution_id,
        mail_bundle=mail_bundle,
        backend_base_url=backend_base_url,
        admin_token=admin_token,
        env_builder=env_builder,
    )


def _call_run_shadow_compare_inputs(
    config: Any,
    period: str,
    execution_id: str,
    *,
    mail_bundle: dict[str, Any] | None = None,
    backend_base_url: str = "",
    admin_token: str = "",
    shadow_failure: dict[str, Any] | None = None,
    host_env_file: Path | None = None,
) -> dict[str, Any]:
    try:
        from scripts.dalton.market_digest_inputs import run_shadow_compare_inputs
    except ImportError:
        from market_digest_inputs import run_shadow_compare_inputs
    return run_shadow_compare_inputs(
        config,
        period,
        execution_id,
        mail_bundle=mail_bundle,
        backend_base_url=backend_base_url,
        admin_token=admin_token,
        shadow_failure=shadow_failure,
        env_builder=_host_gemini_env_builder(host_env_file),
    )


def _load_market_digest_binding(state_root: Path, execution_id: str) -> dict[str, Any]:
    try:
        from scripts.dalton.market_digest_inputs import get_execution_binding
    except ImportError:
        from market_digest_inputs import get_execution_binding
    return get_execution_binding(state_root, execution_id)


def _read_market_digest_page(
    state_root: Path,
    body: Mapping[str, Any],
) -> dict[str, Any]:
    try:
        from scripts.dalton import market_digest_access as helper
    except ImportError:
        import market_digest_access as helper
    return helper.read_market_digest_page(state_root, body)


def _bound_read_target(
    body: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, tuple[int, dict[str, Any]] | None]:
    if set(body) - _BOUND_READ_KEYS:
        return None, _market_digest_reject(400, "unknown_field", "Request keys are not allowed.")
    execution_id = _canonical_automation_execution_id(body.get("automation_execution_id"))
    if execution_id is None:
        return None, _market_digest_reject(
            400,
            "invalid_automation_execution",
            "automation_execution_id must be a canonical UUID.",
        )
    if "period" not in body:
        return None, _market_digest_reject(
            400,
            "invalid_request",
            "period and automation_execution_id are required.",
        )
    period = body.get("period")
    if period not in {"AM", "PM"}:
        return None, _market_digest_reject(400, "invalid_period", "period must be AM or PM.")
    supplied_date = None
    if "date" in body:
        supplied_date = _market_digest_iso_date(body.get("date"))
        if supplied_date is None:
            return None, _market_digest_reject(
                400, "invalid_date", "date must be a real YYYY-MM-DD."
            )
    target = {
        "execution_id": execution_id,
        "period": period,
        "date": supplied_date,
        "offset": body.get("offset") if "offset" in body else None,
        "max_chars": body.get("max_chars") if "max_chars" in body else None,
        "has_offset": "offset" in body,
        "has_max_chars": "max_chars" in body,
    }
    return target, None


def _page_body_for_binding(
    binding: object,
    target: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str | None, tuple[int, dict[str, Any]] | None]:
    if not isinstance(binding, Mapping) or binding.get("ok") is not True:
        code = "binding_corrupt"
        if isinstance(binding, Mapping):
            code = _market_digest_code(binding.get("code")) or code
        if code in _MARKET_DIGEST_BAD_REQUEST:
            status = 400
        elif code in _MARKET_DIGEST_UNAVAILABLE:
            status = 503
        else:
            status = 409
        return None, None, _market_digest_reject(
            status, code, "The execution binding could not be read."
        )
    period = target["period"]
    if binding.get("period") != period:
        return None, None, _market_digest_reject(
            409,
            "period_mismatch",
            "The requested period does not match this execution.",
        )
    authoritative = binding.get("authoritative_date")
    batch_id = binding.get("batch_id")
    hashes = binding.get("hashes")
    input_hash = hashes.get("input_sha256") if isinstance(hashes, Mapping) else None
    ready = (
        isinstance(authoritative, str)
        and _market_digest_iso_date(authoritative) == authoritative
        and batch_id == f"{period}/{authoritative}"
        and isinstance(input_hash, str)
        and _MARKET_DIGEST_HEX64.fullmatch(input_hash) is not None
    )
    if not ready:
        return None, None, _market_digest_reject(
            409, "not_ready", "The prepared batch is not ready to read."
        )
    supplied = target.get("date")
    if supplied is not None and supplied != authoritative:
        return None, None, _market_digest_reject(
            409,
            "date_mismatch",
            "The requested date does not match this execution.",
        )
    page_body: dict[str, Any] = {"period": period, "date": authoritative}
    if target.get("has_offset") is True:
        page_body["offset"] = target.get("offset")
    if target.get("has_max_chars") is True:
        page_body["max_chars"] = target.get("max_chars")
    return page_body, str(input_hash), None


def _page_input_hash(payload: Mapping[str, Any]) -> str | None:
    hashes = payload.get("hashes")
    if not isinstance(hashes, Mapping):
        return None
    value = hashes.get("input_sha256")
    if isinstance(value, str) and _MARKET_DIGEST_HEX64.fullmatch(value):
        return value
    return None


def _market_digest_read_response(result: object) -> tuple[int, dict[str, Any]]:
    if not isinstance(result, dict):
        return _market_digest_unavailable(
            "read_failed",
            "The prepared batch could not be read.",
        )
    status = _market_digest_http_status(result)
    if result.get("ok") is not True:
        for key in _MARKET_DIGEST_DOCUMENT_KEYS:
            result.pop(key, None)
    try:
        encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return _market_digest_unavailable(
            "read_failed",
            "The prepared batch could not be read.",
        )
    if len(encoded) > 128 * 1024:
        return _market_digest_reject(
            409,
            "response_exceeds_bound",
            "The page does not fit in the response bound.",
        )
    return status, result


def _output_bridge_error(status: int, code: str, error: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "error": error, _OUTPUT_BRIDGE: status}


def _validate_output_request(
    action: str,
    body: Mapping[str, Any],
) -> tuple[int, dict[str, Any]] | None:
    allowed = {
        "get": _OUTPUT_GET_KEYS,
        "save": _OUTPUT_SAVE_KEYS,
        "finalize": _OUTPUT_FINALIZE_KEYS,
    }.get(action)
    if allowed is None:
        return _market_digest_reject(400, "invalid_request", "Required output fields are missing.")
    if set(body) - allowed:
        return _market_digest_reject(400, "unknown_field", "Request keys are not allowed.")
    if set(body) != allowed:
        return _market_digest_reject(400, "invalid_request", "Required output fields are missing.")
    if body.get("period") not in {"AM", "PM"}:
        return _market_digest_reject(400, "invalid_period", "period must be AM or PM.")
    if _canonical_automation_execution_id(body.get("automation_execution_id")) is None:
        return _market_digest_reject(
            400,
            "invalid_automation_execution",
            "automation_execution_id must be a canonical UUID.",
        )
    if action == "save" and not isinstance(body.get("markdown"), str):
        return _market_digest_reject(400, "invalid_request", "markdown must be a string.")
    if action == "finalize":
        digest = body.get("body_sha256")
        if not isinstance(digest, str) or _MARKET_DIGEST_HEX64.fullmatch(digest) is None:
            return _market_digest_reject(
                400,
                "hash_mismatch",
                "body_sha256 must be 64 lowercase hex characters.",
            )
    return None


def _load_market_digest_output_config(config_path: Path) -> Any:
    try:
        from scripts.dalton.market_digest_outputs import load_output_config
    except ImportError:
        from market_digest_outputs import load_output_config
    return load_output_config(config_path)


def _call_save_output(config: Any, execution_id: str, period: str, markdown: str) -> dict[str, Any]:
    try:
        from scripts.dalton.market_digest_outputs import save_output
    except ImportError:
        from market_digest_outputs import save_output
    return save_output(config, execution_id, period, markdown)


def _call_get_output(config: Any, execution_id: str, period: str) -> dict[str, Any]:
    try:
        from scripts.dalton.market_digest_outputs import get_output
    except ImportError:
        from market_digest_outputs import get_output
    return get_output(config, execution_id, period, include_body=True)


def _call_finalize_output(
    config: Any,
    execution_id: str,
    period: str,
    body_sha256: str,
    embedder: Any,
) -> dict[str, Any]:
    try:
        from scripts.dalton.market_digest_outputs import finalize_output
    except ImportError:
        from market_digest_outputs import finalize_output
    return finalize_output(config, execution_id, period, body_sha256, embedder=embedder)


def _load_run_json_command() -> Any:
    try:
        from scripts.dalton.market_digest_inputs import run_json_command
    except ImportError:
        from market_digest_inputs import run_json_command
    return run_json_command


def _reject_nonfinite(_name: str) -> None:
    raise ValueError("nonfinite")


def _parse_embed_stdout(stdout: str, expected: int) -> list[list[Any]]:
    try:
        loaded = json.loads(stdout, parse_constant=_reject_nonfinite)
    except (json.JSONDecodeError, ValueError, UnicodeError):
        raise _EmbedError("embed_failed") from None
    if not isinstance(loaded, dict) or loaded.get("ok") is not True:
        raise _EmbedError("embed_failed")
    embeddings = loaded.get("embeddings")
    if not isinstance(embeddings, list) or len(embeddings) != expected:
        raise _EmbedError("embed_failed")
    rows: list[list[Any]] = []
    for item in embeddings:
        if isinstance(item, (str, bytes)) or not isinstance(item, list):
            raise _EmbedError("embed_failed")
        rows.append(item)
    return rows


def _embed_texts(
    texts: list[str],
    model: str,
    *,
    python_executable: Path,
    script_path: Path,
    env: Mapping[str, str],
    runner: Any = None,
    now: Any = None,
    deadline_seconds: float = _EMBED_DEADLINE_S,
    child_timeout_seconds: float = _EMBED_CHILD_TIMEOUT_S,
) -> list[list[Any]]:
    """Embed ``texts`` in ordered batches. Failures raise and return nothing."""
    if not isinstance(texts, list) or not texts:
        raise _EmbedError("embed_failed")
    if not isinstance(model, str) or _OUTPUT_MODEL_RE.fullmatch(model) is None or ".." in model:
        raise _EmbedError("embed_failed")
    for text in texts:
        if not isinstance(text, str) or len(text) > _EMBED_CHUNK_CHARS or "\x00" in text:
            raise _EmbedError("embed_failed")
    clock = time.monotonic if now is None else now
    started = clock()
    command = _load_run_json_command() if runner is None else runner
    rows: list[list[Any]] = []
    argv = [str(python_executable), str(script_path)]
    for offset in range(0, len(texts), _EMBED_BATCH_SIZE):
        batch = texts[offset : offset + _EMBED_BATCH_SIZE]
        remaining = deadline_seconds - (clock() - started)
        if remaining <= 0:
            raise _EmbedError("embed_failed")
        payload = json.dumps(
            {"texts": batch, "model": model},
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        if len(payload) > 2 * 1024 * 1024:
            raise _EmbedError("embed_failed")
        child = command(
            argv,
            env=env,
            timeout_seconds=min(child_timeout_seconds, remaining),
            stdout_limit_bytes=_EMBED_STDOUT_BYTES,
            stderr_limit_bytes=_EMBED_STDERR_BYTES,
            input_bytes=payload,
        )
        if (
            child.returncode != 0
            or child.timed_out
            or child.still_running
            or child.stdout_truncated
        ):
            raise _EmbedError("embed_failed")
        rows.extend(_parse_embed_stdout(child.stdout, len(batch)))
    if len(rows) != len(texts):
        raise _EmbedError("embed_failed")
    return rows


def _bridge_subprocess_env() -> Any:
    try:
        from scripts.dalton import bridge_subprocess_env as mod
    except ImportError:
        import bridge_subprocess_env as mod
    return mod


def _market_digest_embed_base_env() -> dict[str, str]:
    base = {
        "PATH": os.environ.get("PATH", "").strip() or "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": os.environ.get("HOME", "").strip() or str(Path.home()),
        "LANG": os.environ.get("LANG", "").strip() or "en_US.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    for dir_key in ("DALTON_RESEARCH_HOME", "DALTON_RESEARCH_CODE"):
        val = os.environ.get(dir_key, "").strip()
        if val:
            base[dir_key] = val
    proxy = os.environ.get("DALTON_BRIDGE_SUBPROCESS_PROXY", "").strip()
    if proxy:
        base["HTTP_PROXY"] = proxy
        base["HTTPS_PROXY"] = proxy
        no_proxy = _bridge_subprocess_env()._merge_no_proxy(
            os.environ.get("NO_PROXY") or os.environ.get("no_proxy")
        )
        base["NO_PROXY"] = no_proxy
        base["no_proxy"] = no_proxy
    return base


def read_host_env_file_key(host_env_file: Path | None, key: str) -> str:
    """Read one key directly from the startup `--env-file` without putting it in `os.environ`."""
    if not isinstance(host_env_file, Path) or not host_env_file.is_file():
        return ""
    return str(_bridge_subprocess_env().parse_env_file_dict(host_env_file).get(key) or "").strip()


def _market_digest_embed_env(
    repo_root: Path,
    *,
    host_env_file: Path | None = None,
) -> dict[str, str] | None:
    key = read_host_env_file_key(host_env_file, "GEMINI_API_KEY")
    if not key:
        return None
    return _bridge_subprocess_env().build_nonarchive_subprocess_env(
        _market_digest_embed_base_env(),
        extra_env={"GEMINI_API_KEY": key},
        allow_keys=("GEMINI_API_KEY",),
        repo_root=repo_root,
    )


def _market_digest_embed_script() -> Path:
    return _SCRIPTS_DALTON_DIR / "market_digest_embed.py"


def _make_market_digest_embedder(
    prepare_cfg: Any,
    *,
    host_env_file: Path | None = None,
) -> Any:
    script = _market_digest_embed_script()
    if not script.is_file():
        return _output_bridge_error(503, "output_failed", _OUTPUT_FAILED)
    try:
        subproc_env = _market_digest_embed_env(
            Path(prepare_cfg.repo_root),
            host_env_file=host_env_file,
        )
    except Exception as exc:
        logger.warning("market-digest embedding env failed: %s", type(exc).__name__)
        return _output_bridge_error(503, "output_failed", _OUTPUT_FAILED)
    if subproc_env is None:
        return _output_bridge_error(503, "embedding_not_configured", _OUTPUT_EMBED_MISSING)
    python_executable = Path(prepare_cfg.python_executable)

    def embedder(texts: list[str], model: str) -> list[list[Any]]:
        return _embed_texts(
            texts,
            model,
            python_executable=python_executable,
            script_path=script,
            env=subproc_env,
        )

    return embedder


def _market_digest_output_response(action: str, result: object) -> tuple[int, dict[str, Any]]:
    if not isinstance(result, dict):
        return _market_digest_unavailable("output_failed", _OUTPUT_FAILED)
    if _OUTPUT_BRIDGE in result:
        code = _market_digest_code(result.get("code")) or "output_failed"
        error = result.get("error")
        if (
            not isinstance(error, str)
            or len(error) > 200
            or "\n" in error
            or _market_digest_pathlike(error)
        ):
            error = _OUTPUT_FAILED
        status = result.get(_OUTPUT_BRIDGE)
        if status not in {400, 409, 503}:
            status = 503
        return int(status), {"ok": False, "code": code, "error": error}
    cleaned: dict[str, Any] = {}
    for key in _OUTPUT_PUBLIC_KEYS:
        if key not in result:
            continue
        value = _clean_prepare_value(result[key])
        if value is _PREPARE_DROP:
            continue
        cleaned[key] = value
    if action in {"get", "save"} and "markdown" in result:
        markdown = result.get("markdown")
        if not isinstance(markdown, str) or "\x00" in markdown:
            return _market_digest_reject(409, "body_invalid", "The saved markdown is not usable.")
        try:
            size = len(markdown.encode("utf-8"))
        except UnicodeError:
            return _market_digest_reject(409, "body_invalid", "The saved markdown is not usable.")
        if size > _OUTPUT_BODY_BYTES:
            return _market_digest_reject(
                409,
                "response_exceeds_bound",
                "The output result does not fit in the response bound.",
            )
        cleaned["markdown"] = markdown
    try:
        encoded = json.dumps(cleaned, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return _market_digest_unavailable("output_failed", _OUTPUT_FAILED)
    limit = _OUTPUT_FINALIZE_RESPONSE_BYTES if action == "finalize" else _OUTPUT_RESPONSE_BYTES
    if len(encoded) > limit:
        return _market_digest_reject(
            409,
            "response_exceeds_bound",
            "The output result does not fit in the response bound.",
        )
    return 200, cleaned


class MarketDigestInternalRoutes:
    """Thin HTTP adapter mounting the 6 `/internal/market-digest/*` routes on research-host."""

    def __init__(self, *, host_env_file: Path | None = None) -> None:
        self._host_env_file: Path | None = (
            Path(host_env_file).expanduser().resolve() if host_env_file is not None else None
        )

    @staticmethod
    def _state_root() -> Path | None:
        raw = os.environ.get("DALTON_MARKET_DIGEST_STATE_ROOT", "").strip()
        return Path(raw).expanduser() if raw else None

    @staticmethod
    def _prepare_config() -> Path | None:
        raw = os.environ.get("DALTON_MARKET_DIGEST_PREPARE_CONFIG", "").strip()
        return Path(raw).expanduser() if raw else None

    @staticmethod
    def _output_config() -> Path | None:
        raw = os.environ.get("DALTON_MARKET_DIGEST_OUTPUT_CONFIG", "").strip()
        return Path(raw).expanduser() if raw else None

    @staticmethod
    def _backend_internal_url() -> str:
        raw = os.environ.get("DALTON_BACKEND_INTERNAL_URL", "").strip().rstrip("/")
        return raw or ("http://backend:8000" if os.path.exists("/.dockerenv") else "http://127.0.0.1:8000")

    @staticmethod
    def _mail_callback_admin_token() -> str:
        # Inbound auth uses DALTON_RESEARCH_ADMIN_TOKEN (enforced by research_host/app.py),
        # while the outbound Feishu mail callback (`/mail-token`) still authenticates with
        # DALTON_BRIDGE_ADMIN_TOKEN so backend exchange works unchanged before Step 2 cutover.
        return os.environ.get("DALTON_BRIDGE_ADMIN_TOKEN", "").strip()

    async def handle_prepare(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/market-digest/prepare`."""
        body_keys = set(body)
        is_reuse_only = "reuse_only" in body_keys
        is_v2 = (
            "schema_version" in body_keys
            or "mail_bundle" in body_keys
            or is_reuse_only
        )
        allowed_keys = (
            _PREPARE_REQUEST_V2_REUSE_KEYS
            if is_reuse_only
            else (_PREPARE_REQUEST_V2_KEYS if is_v2 else _PREPARE_REQUEST_KEYS)
        )
        if body_keys != allowed_keys:
            if body_keys - allowed_keys:
                status, payload = _market_digest_reject(
                    400, "unknown_field", "Request keys are not allowed."
                )
            else:
                status, payload = _market_digest_reject(
                    400,
                    "invalid_request",
                    (
                        "schema_version, period, automation_execution_id, and reuse_only are required."
                        if is_reuse_only
                        else (
                            "schema_version, period, automation_execution_id, and mail_bundle are required."
                            if is_v2
                            else "period and automation_execution_id are required."
                        )
                    ),
                )
            _log_market_digest_prepare(status, payload)
            return status, payload
        mail_bundle: dict[str, Any] | None = None
        reuse_only = False
        if is_v2:
            raw_sv = body.get("schema_version")
            if isinstance(raw_sv, bool) or raw_sv != 2:
                status, payload = _market_digest_reject(
                    400, "invalid_schema_version", "schema_version must be 2."
                )
                _log_market_digest_prepare(status, payload)
                return status, payload
            if is_reuse_only:
                if body.get("reuse_only") is not True:
                    status, payload = _market_digest_reject(
                        400, "invalid_request", "reuse_only must be true."
                    )
                    _log_market_digest_prepare(status, payload)
                    return status, payload
                reuse_only = True
            else:
                mail_bundle, mb_err = _validate_prepare_mail_bundle(body.get("mail_bundle"))
                if mb_err is not None:
                    _log_market_digest_prepare(mb_err[0], mb_err[1])
                    return mb_err
                assert mail_bundle is not None
                if (
                    mail_bundle.get("production_source") == "legacy_gws"
                    or mail_bundle.get("ingest_backend") in _GMAIL_PROD_SHADOW_BACKENDS
                ):
                    status, payload = _market_digest_reject(
                        400,
                        "invalid_mail_bundle",
                        "Shadow compare requests must use /internal/market-digest/shadow-compare.",
                    )
                    _log_market_digest_prepare(status, payload)
                    return status, payload
        period = body.get("period")
        if period not in {"AM", "PM"}:
            status, payload = _market_digest_reject(
                400, "invalid_period", "period must be AM or PM."
            )
            _log_market_digest_prepare(status, payload)
            return status, payload
        execution_id = _canonical_automation_execution_id(body.get("automation_execution_id"))
        if execution_id is None:
            status, payload = _market_digest_reject(
                400,
                "invalid_automation_execution",
                "automation_execution_id must be a canonical UUID.",
            )
            _log_market_digest_prepare(status, payload)
            return status, payload
        root = self._state_root()
        config_path = self._prepare_config()
        if root is None or config_path is None:
            status, payload = _market_digest_unavailable(
                "not_configured",
                "Market-digest prepare is not configured.",
            )
            _log_market_digest_prepare(status, payload)
            return status, payload
        try:
            loaded = await asyncio.to_thread(_load_market_digest_prepare_config, Path(config_path))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("market-digest prepare config failed: %s", type(exc).__name__)
            status, payload = _market_digest_unavailable(
                "config_invalid",
                "Market-digest prepare config is invalid.",
            )
            _log_market_digest_prepare(status, payload)
            return status, payload
        try:
            same_root = Path(loaded.state_root).resolve() == Path(root).expanduser().resolve()
        except Exception as exc:
            logger.warning("market-digest prepare root check failed: %s", type(exc).__name__)
            status, payload = _market_digest_unavailable(
                "config_invalid",
                "Market-digest prepare config is invalid.",
            )
            _log_market_digest_prepare(status, payload)
            return status, payload
        if not same_root:
            status, payload = _market_digest_unavailable(
                "config_invalid",
                "Market-digest prepare config does not match the read state root.",
            )
            _log_market_digest_prepare(status, payload)
            return status, payload
        try:
            if reuse_only:
                result = await asyncio.to_thread(
                    _call_prepare_execution_inputs,
                    loaded,
                    period,
                    execution_id,
                    reuse_only=True,
                    host_env_file=self._host_env_file,
                )
            elif mail_bundle is None:
                result = await asyncio.to_thread(
                    _call_prepare_execution_inputs,
                    loaded,
                    period,
                    execution_id,
                    host_env_file=self._host_env_file,
                )
            else:
                result = await asyncio.to_thread(
                    _call_prepare_execution_inputs,
                    loaded,
                    period,
                    execution_id,
                    mail_bundle=mail_bundle,
                    backend_base_url=self._backend_internal_url(),
                    admin_token=self._mail_callback_admin_token(),
                    host_env_file=self._host_env_file,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("market-digest prepare failed: %s", type(exc).__name__)
            status, payload = _market_digest_unavailable(
                "prepare_failed",
                "The market-digest batch could not be prepared.",
            )
            _log_market_digest_prepare(status, payload)
            return status, payload
        status, payload = _market_digest_prepare_response(result)
        _log_market_digest_prepare(status, payload)
        return status, payload

    async def handle_shadow_compare(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/market-digest/shadow-compare`."""
        body_keys = set(body)
        is_shadow_failed = "shadow_failure" in body_keys
        allowed_keys = (
            _PREPARE_REQUEST_V2_SHADOW_FAILED_KEYS
            if is_shadow_failed
            else _PREPARE_REQUEST_V2_KEYS
        )
        if body_keys != allowed_keys:
            if body_keys - allowed_keys:
                return _market_digest_reject(400, "unknown_field", "Request keys are not allowed.")
            return _market_digest_reject(
                400,
                "invalid_request",
                "schema_version, period, automation_execution_id, and mail_bundle or shadow_failure are required.",
            )
        raw_sv = body.get("schema_version")
        if isinstance(raw_sv, bool) or raw_sv != 2:
            return _market_digest_reject(
                400, "invalid_schema_version", "schema_version must be 2."
            )
        mail_bundle: dict[str, Any] | None = None
        shadow_failure: dict[str, Any] | None = None
        if is_shadow_failed:
            shadow_failure, sf_err = _validate_prepare_shadow_failure(body.get("shadow_failure"))
            if sf_err is not None:
                return sf_err
        else:
            mail_bundle, mb_err = _validate_prepare_mail_bundle(body.get("mail_bundle"))
            if mb_err is not None:
                return mb_err
            assert mail_bundle is not None
            if (
                mail_bundle.get("production_source") != "legacy_gws"
                or mail_bundle.get("ingest_backend") not in _GMAIL_PROD_SHADOW_BACKENDS
            ):
                return _market_digest_reject(
                    400,
                    "invalid_mail_bundle",
                    "shadow-compare requires a Gmail-production shadow mail_bundle.",
                )
        period = body.get("period")
        if period not in {"AM", "PM"}:
            return _market_digest_reject(400, "invalid_period", "period must be AM or PM.")
        execution_id = _canonical_automation_execution_id(body.get("automation_execution_id"))
        if execution_id is None:
            return _market_digest_reject(
                400,
                "invalid_automation_execution",
                "automation_execution_id must be a canonical UUID.",
            )
        root = self._state_root()
        config_path = self._prepare_config()
        if root is None or config_path is None:
            return _market_digest_unavailable(
                "not_configured",
                "Market-digest prepare is not configured.",
            )
        try:
            loaded = await asyncio.to_thread(_load_market_digest_prepare_config, Path(config_path))
            same_root = Path(loaded.state_root).resolve() == Path(root).expanduser().resolve()
        except asyncio.CancelledError:
            raise
        except Exception:
            return _market_digest_unavailable(
                "config_invalid",
                "Market-digest prepare config is invalid.",
            )
        if not same_root:
            return _market_digest_unavailable(
                "config_invalid",
                "Market-digest prepare config does not match the read state root.",
            )
        try:
            result = await asyncio.to_thread(
                _call_run_shadow_compare_inputs,
                loaded,
                period,
                execution_id,
                mail_bundle=mail_bundle,
                backend_base_url=self._backend_internal_url(),
                admin_token=self._mail_callback_admin_token(),
                shadow_failure=shadow_failure,
                host_env_file=self._host_env_file,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("market-digest shadow-compare failed: %s", type(exc).__name__)
            return _market_digest_unavailable(
                "shadow_compare_failed",
                "The market-digest shadow compare could not be completed.",
            )
        if not isinstance(result, dict):
            return _market_digest_unavailable(
                "shadow_compare_failed",
                "The market-digest shadow compare could not be completed.",
            )
        if result.get("ok") is not True:
            code = str(result.get("code") or "shadow_compare_rejected")
            if code in {
                "binding_missing",
                "binding_corrupt",
                "binding_period_mismatch",
                "attempt_missing",
                "attempt_corrupt",
                "attempt_mismatch",
                "formal_batch_incomplete",
                "formal_archive_missing",
                "empty_shift_coverage_missing",
                "snapshot_hash_mismatch",
            }:
                return 409, result
        return 200, result

    async def handle_read(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle `POST /internal/market-digest/read`."""
        root = self._state_root()
        if root is None:
            status, payload = _market_digest_unavailable(
                "not_configured",
                "DALTON_MARKET_DIGEST_STATE_ROOT is not configured",
            )
            _log_market_digest_read(status, payload)
            return status, payload
        page_body = body
        expected_hash: str | None = None
        if "automation_execution_id" in body:
            bound, rejection = _bound_read_target(body)
            if rejection is not None:
                _log_market_digest_read(rejection[0], rejection[1])
                return rejection
            assert bound is not None
            try:
                binding = await asyncio.to_thread(
                    _load_market_digest_binding,
                    Path(root),
                    bound["execution_id"],
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("market-digest binding read failed: %s", type(exc).__name__)
                status, payload = _market_digest_unavailable(
                    "read_failed",
                    "The prepared batch could not be read.",
                )
                _log_market_digest_read(status, payload)
                return status, payload
            page_body, expected_hash, rejection = _page_body_for_binding(binding, bound)
            if rejection is not None:
                _log_market_digest_read(rejection[0], rejection[1])
                return rejection
            assert page_body is not None
        try:
            result = await asyncio.to_thread(
                _read_market_digest_page,
                Path(root),
                page_body,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("market-digest read failed: %s", type(exc).__name__)
            status, payload = _market_digest_unavailable(
                "read_failed",
                "The prepared batch could not be read.",
            )
            _log_market_digest_read(status, payload)
            return status, payload
        status, payload = _market_digest_read_response(result)
        if expected_hash is not None and payload.get("ok") is True:
            if _page_input_hash(payload) != expected_hash:
                status, payload = _market_digest_reject(
                    409,
                    "hash_mismatch",
                    "The prepared batch hash does not match this execution.",
                )
        _log_market_digest_read(status, payload)
        return status, payload

    def _run_output_sync(self, action: str, body: Mapping[str, Any]) -> dict[str, Any]:
        root = self._state_root()
        prepare_path = self._prepare_config()
        output_path = self._output_config()
        if root is None or prepare_path is None or output_path is None:
            return _output_bridge_error(503, "not_configured", _OUTPUT_NOT_CONFIGURED)
        try:
            prepare_cfg = _load_market_digest_prepare_config(Path(prepare_path))
            output_cfg = _load_market_digest_output_config(Path(output_path))
        except Exception as exc:
            logger.warning("market-digest output config failed: %s", type(exc).__name__)
            return _output_bridge_error(503, "config_invalid", _OUTPUT_CONFIG_INVALID)
        try:
            read_root = Path(root).expanduser().resolve()
            prepare_root = Path(prepare_cfg.state_root).resolve()
            output_root = Path(output_cfg.input_state_root).resolve()
        except Exception as exc:
            logger.warning("market-digest output root check failed: %s", type(exc).__name__)
            return _output_bridge_error(503, "config_invalid", _OUTPUT_CONFIG_INVALID)
        if not (read_root == prepare_root == output_root):
            return _output_bridge_error(503, "config_invalid", _OUTPUT_ROOT_MISMATCH)
        execution_id = str(body["automation_execution_id"])
        period = str(body["period"])
        try:
            if action == "get":
                return _call_get_output(output_cfg, execution_id, period)
            if action == "save":
                return _call_save_output(output_cfg, execution_id, period, str(body["markdown"]))
            embedder = _make_market_digest_embedder(
                prepare_cfg,
                host_env_file=self._host_env_file,
            )
            if isinstance(embedder, dict):
                return embedder
            return _call_finalize_output(
                output_cfg,
                execution_id,
                period,
                str(body["body_sha256"]),
                embedder,
            )
        except Exception as exc:
            logger.warning("market-digest output failed: %s", type(exc).__name__)
            return _output_bridge_error(503, "output_failed", _OUTPUT_FAILED)

    async def handle_output(self, action: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Handle one admin market-digest output route (`get`, `save`, `finalize`)."""
        rejection = _validate_output_request(action, body)
        if rejection is not None:
            _log_market_digest_output(action, rejection[0], rejection[1])
            return rejection
        try:
            result = await asyncio.to_thread(self._run_output_sync, action, body)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("market-digest output failed: %s", type(exc).__name__)
            status, payload = _market_digest_unavailable("output_failed", _OUTPUT_FAILED)
            _log_market_digest_output(action, status, payload)
            return status, payload
        status, payload = _market_digest_output_response(action, result)
        _log_market_digest_output(action, status, payload)
        return status, payload

    async def handle_output_get(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self.handle_output("get", body)

    async def handle_output_save(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self.handle_output("save", body)

    async def handle_output_finalize(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return await self.handle_output("finalize", body)

    def register_internal_routes(self, registry: ConnectorRegistry) -> None:
        registry.register_internal_route(
            "POST",
            "market-digest/prepare",
            CapabilityId.FUND_AUTOMATIONS,
            _with_max_body_bytes(self.handle_prepare, DEFAULT_INTERNAL_REQUEST_BYTES),
        )
        registry.register_internal_route(
            "POST",
            "market-digest/shadow-compare",
            CapabilityId.FUND_AUTOMATIONS,
            _with_max_body_bytes(self.handle_shadow_compare, DEFAULT_INTERNAL_REQUEST_BYTES),
        )
        registry.register_internal_route(
            "POST",
            "market-digest/read",
            CapabilityId.FUND_AUTOMATIONS,
            _with_max_body_bytes(self.handle_read, DEFAULT_INTERNAL_REQUEST_BYTES),
        )
        registry.register_internal_route(
            "POST",
            "market-digest/output/get",
            CapabilityId.FUND_AUTOMATIONS,
            _with_max_body_bytes(self.handle_output_get, DEFAULT_INTERNAL_REQUEST_BYTES),
        )
        registry.register_internal_route(
            "POST",
            "market-digest/output/save",
            CapabilityId.FUND_AUTOMATIONS,
            _with_max_body_bytes(self.handle_output_save, MARKET_DIGEST_OUTPUT_SAVE_REQUEST_BYTES),
        )
        registry.register_internal_route(
            "POST",
            "market-digest/output/finalize",
            CapabilityId.FUND_AUTOMATIONS,
            _with_max_body_bytes(self.handle_output_finalize, DEFAULT_INTERNAL_REQUEST_BYTES),
        )


__all__ = [
    "DEFAULT_INTERNAL_REQUEST_BYTES",
    "MARKET_DIGEST_OUTPUT_SAVE_REQUEST_BYTES",
    "MarketDigestInternalRoutes",
    "_market_digest_embed_base_env",
    "read_host_env_file_key",
]
