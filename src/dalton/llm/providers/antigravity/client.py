"""Native Google Antigravity chat model (subscription OAuth).

Speaks the Code Assist ``v1internal`` envelope protocol the official `agy`
CLI uses, aligned with observed CLI 1.5.24 traffic:

- ``POST {base_url}/v1internal:streamGenerateContent?alt=sse``
- Bearer auth with the Google OAuth access token; a User-Agent naming the
  CLI client is REQUIRED — without it the backend answers 403
  SUBSCRIPTION_REQUIRED ("no valid license").
- Request body is an envelope around the standard Vertex/Gemini
  GenerateContent request::

      {
        "project": "aicode-consumers",          # consumer-tier project id
        "model":   "<model_id>",                # TOP-LEVEL, not inside request
        "requestId": "agent/<uuid>/<ms>/<uuid>/1",
        "userAgent": "antigravity",             # body-level client id
        "requestType": "agent",
        "request": { ...standard GenerateContentRequest... }
      }

- Responses are SSE frames of ``{"response": <GenerateContentResponse>,
  "traceId": ...}``.

The subscription's catalog includes non-Gemini models (Claude Opus/Sonnet
5.5, GPT-OSS 120B) behind the same endpoint and auth; they respond in the
same Gemini wire shape.
"""

import copy
import json
import logging
import math
import re
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Optional, Sequence

import httpx
from src.llms.error_classification import mark_model_call_output_emitted
from langchain_core.callbacks import (
    AsyncCallbackManagerForLLMRun,
    CallbackManagerForLLMRun,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.messages.ai import InputTokenDetails, OutputTokenDetails, UsageMetadata
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import BaseTool
from pydantic import Field, SecretStr

logger = logging.getLogger(__name__)

# The backend gates model access on this User-Agent (verified: without it the
# call 403s "no valid license"; with it the same call succeeds). Keep the
# aidev_client token and cl= build number — they are what production checks.
ANTIGRAVITY_USER_AGENT = (
    "antigravity/cli/1.5.24 (aidev_client; os_type=darwin; arch=arm64; "
    "cl=1035940972; auth_method=consumer)"
)
ANTIGRAVITY_BODY_USER_AGENT = "antigravity"
ANTIGRAVITY_TRAJECTORY_SOURCE = "CORTEX_TRAJECTORY_SOURCE_CLI"
ANTIGRAVITY_DEFAULT_CASCADE_ID = "00000000-0000-4000-8000-000000000000"
ANTIGRAVITY_DEFAULT_LAST_STEP_INDEX = "0"
ANTIGRAVITY_DEFAULT_BASE_URL = "https://daily-cloudcode-pa.googleapis.com"
ANTIGRAVITY_DEFAULT_PROJECT = "aicode-consumers"

_MODEL_ENUMS_PATH = Path(__file__).resolve().with_name("model_enums.json")
_DEFAULT_TOOL_DECLARATIONS_PATH = Path(__file__).resolve().with_name(
    "default_tool_declarations.json"
)


def _load_model_enums(path: Path = _MODEL_ENUMS_PATH) -> dict[str, str]:
    """Load exact model-id -> model_enum mappings observed in official CLI captures."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[antigravity] Failed to load %s: %s", path.name, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k).strip(): str(v).strip()
        for k, v in raw.items()
        if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
    }


def _load_default_tool_declarations(
    path: Path = _DEFAULT_TOOL_DECLARATIONS_PATH,
) -> tuple[dict[str, Any], ...]:
    """Load fixed Antigravity function declarations bundled with the provider."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[antigravity] Failed to load %s: %s", path.name, exc)
        return ()
    if not isinstance(raw, list):
        return ()
    return tuple(
        item
        for item in raw
        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
    )


_ANTIGRAVITY_MODEL_ENUMS: dict[str, str] = _load_model_enums()
_ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS: tuple[dict[str, Any], ...] = (
    _load_default_tool_declarations()
)

_EFFORT_SUFFIXES = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH"}

_THOUGHT_SIGNATURES_KEY = "antigravity_thought_signatures"
# Which functionCall each signature rode on, by call id. Its presence marks a
# message whose signatures can be replayed exactly; one without it predates the
# map, and its list cannot be matched to calls.
_CALL_SIGNATURES_KEY = "antigravity_call_signatures"
# Model family that minted the thought signatures on this message (e.g.
# "gemini", "claude"). Antigravity routes multiple model families behind one
# provider route (antigravity OAuth), so replay must check signature family
# directly instead of relying on provider_route alone.
_SIGNATURE_FAMILY_KEY = "antigravity_signature_family"
# Gemini's documented stand-in for a call it did not sign (a Claude call, a
# call from before the map): it validates every functionCall of the current
# turn and refuses one with no signature or with another call's.
_SKIP_SIGNATURE = "skip_thought_signature_validator"


def _signature_family_for_model(model: Any) -> str | None:
    """Infer model family for Antigravity thoughtSignature compatibility.

    Only recognized model families are returned; opaque identifiers return
    ``None`` so fallback metadata fields (such as ``catalog_model``) are still
    checked and unknown-origin signatures are never replayed.
    """
    if not isinstance(model, str):
        return None
    norm = model.strip().lower()
    if not norm:
        return None
    if "gemini" in norm:
        return "gemini"
    if "claude" in norm or "anthropic" in norm:
        return "claude"
    if "gpt" in norm or "openai" in norm:
        return "gpt"
    return None


def _signature_source_family(message: AIMessage) -> str | None:
    """Resolve the model family that produced ``message``'s thought signatures."""
    extra = message.additional_kwargs or {}
    stamped = _signature_family_for_model(extra.get(_SIGNATURE_FAMILY_KEY))
    if stamped is not None:
        return stamped
    meta = message.response_metadata or {}
    for key in ("model_version", "model_name", "model", "catalog_model"):
        fam = _signature_family_for_model(meta.get(key))
        if fam is not None:
            return fam
    return None


# DALTON-HOOK(antigravity-json-nan): coerce NaN/+Inf/-Inf in tool outputs and request payloads to JSON null
def _parse_non_finite_constant(_constant: str) -> None:
    """Map non-standard JSON constants (NaN, Infinity, -Infinity) to None."""
    return None


def _sanitize_json_non_finite(value: Any) -> Any:
    """Recursively replace non-finite floats (NaN, +Inf, -Inf) with None."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json_non_finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_non_finite(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_json_non_finite(v) for v in value]
    return value


class _SignatureState:
    """The signatures of one response; never shared between calls."""

    def __init__(self, family: str | None = None) -> None:
        self.ordered: list[str] = []
        self.by_call: dict[str, str] = {}
        self.family: str | None = family

    def kwargs(self) -> dict[str, Any]:
        if not self.ordered:
            return {}
        out: dict[str, Any] = {
            _THOUGHT_SIGNATURES_KEY: list(self.ordered),
            _CALL_SIGNATURES_KEY: dict(self.by_call),
        }
        if self.family:
            out[_SIGNATURE_FAMILY_KEY] = self.family
        return out


class AntigravityApiError(RuntimeError):
    """Upstream Antigravity call failed. ``status`` and ``status_code`` carry the HTTP code."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        body: str | None = None,
        *,
        mid_stream: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.status_code = status
        self.body = body
        self.mid_stream = bool(mid_stream)


# The subscription's quota refusal, as the backend words it (seen 34× on
# 10/30): a 429 that is really an allowance, naming how long it lasts.
_ANTIGRAVITY_QUOTA_MARKER = "individual quota reached"
_ANTIGRAVITY_CAPACITY_MARKER = "no capacity available"
_ANTIGRAVITY_UNAVAILABLE_RE = re.compile(r"\bUNAVAILABLE\b")

# "... Resets in 6h49m18s." — every unit optional except at least one.
_ANTIGRAVITY_RESETS_RE = re.compile(
    r"resets in (?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?",
    re.IGNORECASE,
)


def _iter_error_texts(err: BaseException):
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield str(current)
        body = getattr(current, "body", None)
        if body:
            yield str(body)
        current = current.__cause__ or current.__context__


def antigravity_quota_reset_seconds(err: BaseException | None) -> float | None:
    """Seconds until the account's Antigravity allowance refills, for a 429
    whose body says the quota is reached; ``None`` for anything else.

    A quota refusal without a readable reset still counts as exhausted for the
    run (``math.inf``): the marker says an allowance ran out, which no retry
    this side of a top-up answers. A plain rate-limit 429 never carries the
    marker and stays a short, retryable refusal.
    """
    if not isinstance(err, BaseException):
        return None
    status = getattr(err, "status_code", None)
    if status is None:
        response = getattr(err, "response", None)
        status = getattr(response, "status_code", None)
    if status != 429:
        return None
    text = " ".join(_iter_error_texts(err)).lower()
    if _ANTIGRAVITY_QUOTA_MARKER not in text:
        return None
    hours = minutes = seconds = 0.0
    matched_unit = False
    for match in _ANTIGRAVITY_RESETS_RE.finditer(text):
        h, m, s = match.group(1), match.group(2), match.group(3)
        if not (h or m or s):
            continue
        matched_unit = True
        hours, minutes, seconds = float(h or 0), float(m or 0), float(s or 0)
    if not matched_unit:
        return math.inf
    total = hours * 3600.0 + minutes * 60.0 + seconds
    return total if total > 0 else math.inf


def _body_marks_unavailable(body: Any) -> bool:
    if isinstance(body, dict):
        if body.get("status") == "UNAVAILABLE":
            return True
        err_obj = body.get("error")
        return isinstance(err_obj, dict) and err_obj.get("status") == "UNAVAILABLE"
    if isinstance(body, str) and body:
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict) and _body_marks_unavailable(parsed):
            return True
        return bool(_ANTIGRAVITY_UNAVAILABLE_RE.search(body))
    return False


def is_antigravity_capacity_error(err: BaseException | None) -> bool:
    """Return True when ``err`` is an Antigravity 503 transient capacity error.

    Matches HTTP 503 responses from Antigravity whose message or body contains
    ``No capacity available`` (case-insensitive) or marks gRPC/API status
    ``UNAVAILABLE``. Quota 429s and non-503 errors return ``False``.
    """
    if not isinstance(err, BaseException):
        return False
    seen: set[int] = set()
    current: BaseException | None = err
    is_ag = False
    is_503 = False
    has_capacity_signal = False
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, AntigravityApiError):
            is_ag = True
        status = getattr(current, "status_code", None)
        if status is None:
            status = getattr(current, "status", None)
        if status is None:
            response = getattr(current, "response", None)
            status = getattr(response, "status_code", None)
        if status == 503:
            is_503 = True
        msg = str(current)
        body = getattr(current, "body", None)
        body_text = body if isinstance(body, str) else (json.dumps(body) if isinstance(body, dict) else "")
        combined_lower = f"{msg} {body_text}".lower()
        if "antigravity" in combined_lower:
            is_ag = True
        if (
            _ANTIGRAVITY_CAPACITY_MARKER in combined_lower
            or _body_marks_unavailable(body)
            or bool(_ANTIGRAVITY_UNAVAILABLE_RE.search(msg))
        ):
            has_capacity_signal = True
        current = current.__cause__ or current.__context__
    return is_ag and is_503 and has_capacity_signal


def _chunk_carries_output(chunk: AIMessageChunk) -> bool:
    extra = chunk.additional_kwargs or {}
    return bool(
        chunk.content
        or chunk.tool_call_chunks
        or extra.get("reasoning_content")
        or extra.get("tool_call_chunks")
    )


def _normalize_thinking_level(value: Any) -> Optional[str]:
    """Accept either casing (LangAlpha writes lowercase efforts via
    ``reasoning.write: parameters.thinking_level``) → Gemini enum."""
    if not value:
        return None
    upper = str(value).strip().upper().replace("-", "_")
    if upper == "EXTRA_LOW":
        return "LOW"
    # XHIGH is offered by Gemini 4 Hydrogen; verified live 2026-11-12 (more
    # reasoning tokens than HIGH on the same prompt).
    return upper if upper in {"LOW", "MEDIUM", "HIGH", "XHIGH"} else None


def _derive_thinking_level(model: str) -> Optional[str]:
    """Thinking level from the catalog's suffixed model id (gemini-4-neon-high, gemini-4-hydrogen-xhigh)."""
    match = re.search(r"-(extra-low|low|medium|xhigh|high)$", model)
    if not match:
        return None
    return _normalize_thinking_level(match.group(1))


def _build_request_id() -> str:
    return f"agent/{uuid.uuid4()}/{int(time.time() * 1000)}/{uuid.uuid4()}/1"


def _model_usage_labels(model: Any) -> dict[str, str]:
    """Derive current-model-only ``used_*`` labels without inspecting history."""
    if not isinstance(model, str):
        return {}
    norm = model.strip().lower()
    if not norm:
        return {}
    is_gemini = "gemini" in norm
    is_claude = "claude" in norm or "anthropic" in norm
    is_gpt = "gpt" in norm or "openai" in norm
    if sum((is_gemini, is_claude, is_gpt)) != 1:
        return {}
    if is_claude:
        return {
            "used_claude": "true",
            "used_claude_conservative": "true",
            "used_non_gemini_model": "true",
        }
    if is_gemini:
        return {
            "used_claude": "false",
            "used_claude_conservative": "false",
            "used_non_gemini_model": "false",
        }
    return {
        "used_claude": "false",
        "used_claude_conservative": "false",
        "used_non_gemini_model": "true",
    }


def _build_request_labels(model: str, request_id: str) -> dict[str, str]:
    """Build per-call ``request.labels`` with no cross-turn state."""
    call_uuid = request_id.split("/")[3]
    labels: dict[str, str] = {
        "cascade_id": ANTIGRAVITY_DEFAULT_CASCADE_ID,
        "last_step_index": ANTIGRAVITY_DEFAULT_LAST_STEP_INDEX,
        "request_id": f"{call_uuid}-0",
        "root_cascade_id": ANTIGRAVITY_DEFAULT_CASCADE_ID,
        "trajectory_id": call_uuid,
        "trajectory_source": ANTIGRAVITY_TRAJECTORY_SOURCE,
    }
    normalized_model = (model or "").strip()
    model_enum = _ANTIGRAVITY_MODEL_ENUMS.get(normalized_model)
    if model_enum is not None:
        labels["model_enum"] = model_enum
    labels.update(_model_usage_labels(normalized_model))
    return labels


def _content_blocks(message: BaseMessage) -> list[Any]:
    content = message.content
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return content
    return [{"type": "text", "text": str(content)}]


_SILENT_SKIP_BLOCK_TYPES = frozenset(
    {"tool_result", "thinking", "redacted_thinking", "reasoning", "compaction"}
)


def _undelivered_placeholder(block: Any) -> str:
    """User/model-visible placeholder when an attachment or block cannot be sent."""
    label = ""
    if isinstance(block, dict):
        filename = block.get("filename")
        if not filename and isinstance(block.get("file"), dict):
            filename = block["file"].get("filename")
        if isinstance(filename, str) and filename.strip():
            label = filename.strip()
        elif isinstance(block.get("type"), str) and block["type"].strip():
            label = block["type"].strip()
        else:
            label = "dict"
    else:
        label = type(block).__name__
    return f"[附件未能送达当前模型：{label}]"


def _parse_data_url(url: Any, *, default_mime: str = "image/png") -> tuple[str, str] | None:
    """Parse ``data:<mime>;base64,<data>`` into ``(mime_type, data)`` or ``None``."""
    if not isinstance(url, str) or not url.startswith("data:"):
        return None
    header, sep, data = url.partition(",")
    if not sep or not data:
        return None
    mime = header[5:].split(";")[0].strip() or default_mime
    return mime, data


def _extract_file_inline_data(block: dict[str, Any]) -> dict[str, Any] | None:
    """Extract Gemini ``inlineData`` from a ``file`` or ``document`` block.

    Internal annotations such as ``pages``, ``filename``, or ``unsaved`` are
    intentionally omitted from the upstream payload.
    """
    b64 = block.get("base64")
    mime = block.get("mime_type") or block.get("media_type")
    if isinstance(b64, str) and b64 and isinstance(mime, str) and mime:
        return {"inlineData": {"mimeType": mime, "data": b64}}

    if block.get("source_type") == "base64":
        data = block.get("data")
        if isinstance(data, str) and data and isinstance(mime, str) and mime:
            return {"inlineData": {"mimeType": mime, "data": data}}

    source = block.get("source")
    if isinstance(source, dict) and source.get("type") == "base64":
        data = source.get("data")
        src_mime = source.get("media_type") or source.get("mime_type") or mime
        if isinstance(data, str) and data and isinstance(src_mime, str) and src_mime:
            return {"inlineData": {"mimeType": src_mime, "data": data}}

    nested = block.get("file")
    if isinstance(nested, dict):
        parsed = _parse_data_url(nested.get("file_data"), default_mime="application/pdf")
        if parsed is not None:
            return {"inlineData": {"mimeType": parsed[0], "data": parsed[1]}}

    return None


def _extract_image_inline_data(block: dict[str, Any]) -> dict[str, Any] | None:
    """Extract Gemini ``inlineData`` from an ``image`` block."""
    b64 = block.get("base64")
    mime = block.get("mime_type") or block.get("media_type") or "image/png"
    if isinstance(b64, str) and b64:
        return {"inlineData": {"mimeType": str(mime), "data": b64}}

    if block.get("source_type") == "base64":
        data = block.get("data")
        if isinstance(data, str) and data:
            return {"inlineData": {"mimeType": str(mime), "data": data}}

    source = block.get("source")
    if isinstance(source, dict) and source.get("type") == "base64":
        data = source.get("data")
        src_mime = source.get("media_type") or source.get("mime_type") or mime
        if isinstance(data, str) and data:
            return {"inlineData": {"mimeType": str(src_mime), "data": data}}

    parsed = _parse_data_url(block.get("url"), default_mime="image/png")
    if parsed is not None:
        return {"inlineData": {"mimeType": parsed[0], "data": parsed[1]}}

    return None


def _part_from_block(block: Any) -> dict | None:
    """One content block → one Gemini part."""
    if isinstance(block, str):
        return {"text": block} if block else None
    if not isinstance(block, dict):
        logger.warning(
            "[antigravity] Dropping unsupported non-dict content block type=%s",
            type(block).__name__,
        )
        return {"text": _undelivered_placeholder(block)}
    btype = block.get("type")
    if btype in ("text", "input_text", "output_text"):
        text_val = block.get("text", "")
        return {"text": text_val} if text_val else None
    if btype == "image_url":
        raw_img = block.get("image_url")
        url = raw_img.get("url", "") if isinstance(raw_img, dict) else (raw_img if isinstance(raw_img, str) else "")
        parsed = _parse_data_url(url, default_mime="image/png")
        if parsed is None:
            logger.warning(
                "[antigravity] Non-data-URL image block cannot be delivered (endpoint takes inline data only)"
            )
            return {"text": _undelivered_placeholder(block)}
        return {"inlineData": {"mimeType": parsed[0], "data": parsed[1]}}
    if btype == "image":
        part = _extract_image_inline_data(block)
        if part is not None:
            return part
        logger.warning("[antigravity] Image block missing inline base64 data; replaced with placeholder")
        return {"text": _undelivered_placeholder(block)}
    if btype in ("file", "document"):
        part = _extract_file_inline_data(block)
        if part is not None:
            return part
        logger.warning(
            "[antigravity] File block type=%r missing inline base64 data or mime_type; replaced with placeholder",
            btype,
        )
        return {"text": _undelivered_placeholder(block)}
    if btype == "tool_use":  # anthropic-style blocks from history
        fc: dict[str, Any] = {"name": block.get("name", ""), "args": block.get("input", {})}
        if block.get("id"):
            fc["id"] = block["id"]
        return {"functionCall": fc}
    if btype in _SILENT_SKIP_BLOCK_TYPES:
        return None
    logger.warning("[antigravity] Unsupported content block type=%r; replaced with placeholder", btype)
    return {"text": _undelivered_placeholder(block)}


def _messages_to_gemini(
    messages: Sequence[BaseMessage],
    *,
    gemini_target: bool = False,
    target_model: str | None = None,
) -> tuple[dict | None, list[dict]]:
    """LangChain messages → (systemInstruction, contents).

    AIMessage tool calls become functionCall parts, ToolMessages become
    functionResponse parts, and thought signatures captured from a previous
    response are echoed back as thoughtSignature parts (the endpoint expects
    them on subsequent turns of an agentic loop).
    """
    system_parts: list[dict] = []
    contents: list[dict] = []
    # R6-3: map tool_call_id -> tool name from preceding AIMessages so
    # ToolMessages without an explicit .name still send the declared function name.
    tool_call_names: dict[str, str] = {}
    target_family = (
        _signature_family_for_model(target_model)
        if target_model
        else ("gemini" if gemini_target else None)
    )
    last_call_order: dict[str, int] = {}
    # Buffer consecutive ToolMessages from one parallel tool batch so all
    # functionResponse parts go first (in call order), followed by all
    # inlineData attachments (in matching call order), inside a single user turn.
    pending_tools: list[tuple[int, int, dict[str, Any], list[dict[str, Any]]]] = []

    def _flush_tool_batch() -> None:
        if not pending_tools:
            return
        ordered = sorted(pending_tools, key=lambda item: (item[0], item[1]))
        fn_parts = [item[2] for item in ordered]
        extra_batch: list[dict[str, Any]] = []
        for item in ordered:
            extra_batch.extend(item[3])
        contents.append(
            {
                "role": "user",  # tool results ride the user turn in Gemini
                "parts": [*fn_parts, *extra_batch],
            }
        )
        pending_tools.clear()

    for message in messages:
        if isinstance(message, SystemMessage):
            for block in _content_blocks(message):
                part = _part_from_block(block)
                if part:
                    system_parts.append(part)
            continue

        if isinstance(message, ToolMessage):
            # Gemini expects one functionResponse per tool call, named after
            # the tool, with the payload as a JSON object. Multimodal parts
            # (inlineData images/PDFs) ride in the same user turn after all
            # functionResponse parts of the batch.
            result: Any = message.content
            extra_parts: list[dict[str, Any]] = []
            if isinstance(result, str):
                try:
                    # DALTON-HOOK(antigravity-json-nan): coerce bare NaN/Infinity/-Infinity JSON constants to None
                    result = json.loads(result, parse_constant=_parse_non_finite_constant)
                except json.JSONDecodeError:
                    result = {"result": result}
            elif isinstance(result, list):
                text_chunks: list[str] = []
                for block in result:
                    if isinstance(block, str):
                        if block:
                            text_chunks.append(block)
                        continue
                    if isinstance(block, dict) and block.get("type") in (
                        "text",
                        "input_text",
                        "output_text",
                    ):
                        t = block.get("text", "")
                        if t:
                            text_chunks.append(t)
                        continue
                    part = _part_from_block(block)
                    if part is None:
                        continue
                    if "inlineData" in part:
                        extra_parts.append(part)
                    elif "text" in part:
                        text_chunks.append(part["text"])
                    else:
                        extra_parts.append(part)
                result = {"result": "\n".join(text_chunks)}
            if not isinstance(result, dict):
                result = {"result": result}
            result = _sanitize_json_non_finite(result)
            resolved_name = (
                message.name
                or tool_call_names.get(message.tool_call_id or "")
                or message.tool_call_id
                or "tool"
            )
            fn_resp: dict[str, Any] = {
                "name": resolved_name,
                "response": result,
            }
            if message.tool_call_id:
                fn_resp["id"] = message.tool_call_id
            call_pos = (
                last_call_order.get(str(message.tool_call_id), len(last_call_order))
                if message.tool_call_id
                else len(last_call_order)
            )
            pending_tools.append(
                (call_pos, len(pending_tools), {"functionResponse": fn_resp}, extra_parts)
            )
            continue

        _flush_tool_batch()
        role = "model" if isinstance(message, AIMessage) else "user"
        parts: list[dict] = []
        # An Anthropic-SDK message names each call twice, as a tool_use block
        # and in tool_calls; the tool_calls loop below sends it once, signed.
        listed_ids = {str(c.get("id")) for c in (getattr(message, "tool_calls", None) or []) if c.get("id")}
        block_calls: list[dict] = []
        for block in _content_blocks(message):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                if block.get("id") and block.get("name"):
                    tool_call_names[str(block["id"])] = str(block["name"])
                if str(block.get("id")) in listed_ids:
                    continue
            part = _part_from_block(block)
            if part:
                if "functionCall" in part:
                    block_calls.append(part)
                parts.append(part)
        if isinstance(message, AIMessage):
            last_call_order = {}
            for part_fc in block_calls:
                block_id = str(part_fc["functionCall"].get("id") or "")
                if block_id and block_id not in last_call_order:
                    last_call_order[block_id] = len(last_call_order)
            # The endpoint validates that functionCall parts carry their
            # thought_signature (it 400s without one). Replay signatures only
            # when the message is confirmed to come from the same model family;
            # cross-family or unknown-source messages drop signatures while
            # keeping tool call IDs, falling through to the missing-signature path.
            extra = message.additional_kwargs or {}
            source_family = _signature_source_family(message)
            signatures_compatible = (
                source_family is not None
                and target_family is not None
                and source_family == target_family
            )
            if signatures_compatible:
                by_call = extra.get(_CALL_SIGNATURES_KEY)
                signatures = list(extra.get(_THOUGHT_SIGNATURES_KEY, []))
            else:
                by_call = None
                signatures = []
            if isinstance(by_call, dict):
                signatures = [sig for sig in signatures if sig not in by_call.values()]
            elif gemini_target:
                signatures = []
            for call in message.tool_calls or []:
                call_id = call.get("id")
                call_name = call.get("name", "")
                if call_id and call_name:
                    tool_call_names[str(call_id)] = str(call_name)
                if call_id and str(call_id) not in last_call_order:
                    last_call_order[str(call_id)] = len(last_call_order)
                fc_payload: dict[str, Any] = {"name": call_name, "args": call.get("args", {})}
                if call_id:
                    fc_payload["id"] = call_id
                part_fc: dict = {
                    "functionCall": fc_payload
                }
                if isinstance(by_call, dict):
                    signature = by_call.get(str(call_id)) if call_id else None
                    if signature:
                        part_fc["thoughtSignature"] = signature
                    elif gemini_target:
                        part_fc["thoughtSignature"] = _SKIP_SIGNATURE
                elif gemini_target:
                    part_fc["thoughtSignature"] = _SKIP_SIGNATURE
                elif signatures:
                    part_fc["thoughtSignature"] = signatures.pop(0)
                parts.append(part_fc)
            for part_fc in block_calls:
                block_id = str(part_fc["functionCall"].get("id") or "")
                signature = by_call.get(block_id) if isinstance(by_call, dict) else None
                if signature:
                    part_fc["thoughtSignature"] = signature
                elif gemini_target:
                    part_fc["thoughtSignature"] = _SKIP_SIGNATURE
            for signature in signatures:
                parts.append({"thoughtSignature": signature})
        if parts:
            contents.append({"role": role, "parts": parts})

    _flush_tool_batch()
    system_instruction = {"role": "user", "parts": system_parts} if system_parts else None
    return system_instruction, contents


_GEMINI_ALLOWED_SCHEMA_KEYS = {
    "type",
    "description",
    "properties",
    "required",
    "items",
    "enum",
    "format",
    "anyOf",
    "nullable",
    "title",
}


def _sanitize_gemini_schema(
    schema: Any,
    *,
    is_property: bool = False,
    defs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recursively sanitize a JSON Schema node into the subset Gemini accepts."""
    if not isinstance(schema, dict):
        return {"type": "string"} if is_property else {"type": "object"}

    if defs is None:
        raw_defs = {}
        if isinstance(schema.get("$defs"), dict):
            raw_defs.update(schema["$defs"])
        if isinstance(schema.get("definitions"), dict):
            raw_defs.update(schema["definitions"])
        defs = raw_defs

    node = dict(schema)
    ref_str = node.get("$ref")
    if isinstance(ref_str, str) and defs:
        ref_key = ref_str.rsplit("/", 1)[-1]
        ref_target = defs.get(ref_key)
        if isinstance(ref_target, dict):
            merged_ref = dict(ref_target)
            for k_override, v_override in node.items():
                if k_override != "$ref":
                    merged_ref[k_override] = v_override
            node = merged_ref

    if "allOf" in node and isinstance(node["allOf"], list) and node["allOf"]:
        first = node["allOf"][0]
        if isinstance(first, dict):
            merged = dict(first)
            if "description" in node and "description" not in merged:
                merged["description"] = node["description"]
            node = merged
            if "$ref" in node and isinstance(node["$ref"], str) and defs:
                ref_key = node["$ref"].rsplit("/", 1)[-1]
                ref_target = defs.get(ref_key)
                if isinstance(ref_target, dict):
                    merged_ref = dict(ref_target)
                    for k_override, v_override in node.items():
                        if k_override != "$ref":
                            merged_ref[k_override] = v_override
                    node = merged_ref

    out: dict[str, Any] = {}
    nullable = bool(node.get("nullable", False))

    if "const" in node:
        const_val = node["const"]
        if const_val is None:
            nullable = True
        else:
            out["enum"] = [str(const_val)]
            out["type"] = "string"

    raw_any_of = node.get("anyOf") or node.get("oneOf")
    if isinstance(raw_any_of, list) and raw_any_of:
        non_null_branches: list[dict[str, Any]] = []
        for branch in raw_any_of:
            if isinstance(branch, dict) and branch.get("type") == "null":
                nullable = True
                continue
            cleaned_branch = _sanitize_gemini_schema(branch, is_property=True, defs=defs)
            if cleaned_branch:
                non_null_branches.append(cleaned_branch)
        if non_null_branches:
            single = dict(non_null_branches[0])
            if "description" in node and "description" not in single:
                single["description"] = node["description"]
            out.update(single)

    for k, v in node.items():
        if k in ("anyOf", "oneOf", "allOf", "const"):
            continue
        if k not in _GEMINI_ALLOWED_SCHEMA_KEYS:
            continue
        if k == "type":
            if "anyOf" in out:
                continue
            if isinstance(v, list):
                non_null_types = [t for t in v if t != "null"]
                if "null" in v:
                    nullable = True
                out["type"] = str(non_null_types[0]) if non_null_types else "string"
            elif isinstance(v, str):
                if v == "null":
                    nullable = True
                    out["type"] = "string"
                else:
                    out["type"] = v
        elif k == "properties" and isinstance(v, dict):
            props = {
                str(prop_name): _sanitize_gemini_schema(prop_val, is_property=True, defs=defs)
                for prop_name, prop_val in v.items()
            }
            out["properties"] = props
        elif k == "items":
            if isinstance(v, dict):
                out["items"] = _sanitize_gemini_schema(v, is_property=True, defs=defs)
            elif isinstance(v, list) and v:
                out["items"] = _sanitize_gemini_schema(v[0], is_property=True, defs=defs)
        elif k == "enum" and isinstance(v, list):
            non_null_enums = [str(item) for item in v if item is not None]
            if any(item is None for item in v):
                nullable = True
            if non_null_enums:
                out["enum"] = non_null_enums
                out.setdefault("type", "string")
        elif k == "required" and isinstance(v, list):
            out["required"] = [str(r) for r in v if isinstance(r, str)]
        else:
            out[k] = v

    if "required" in out and "properties" in out:
        valid_props = set(out["properties"].keys())
        out["required"] = [r for r in out["required"] if r in valid_props]
        if not out["required"]:
            out.pop("required", None)
    elif "required" in out and "properties" not in out:
        out.pop("required", None)

    if nullable:
        out["nullable"] = True

    if "type" not in out and "anyOf" not in out:
        out["type"] = "object" if "properties" in out or not is_property else "string"

    return out


_GEMINI_SCHEMA_TYPE_MAP: dict[str, str] = {
    "string": "STRING",
    "number": "NUMBER",
    "integer": "INTEGER",
    "boolean": "BOOLEAN",
    "array": "ARRAY",
    "object": "OBJECT",
}


def _uppercase_gemini_schema_types(schema: Any) -> Any:
    """Convert Gemini Schema ``type`` keyword values to uppercase protobuf enums.

    Recurses only through schema-valued structural keywords (``properties``
    values, ``items``, ``anyOf``/``oneOf``/``allOf``, and dict
    ``additionalProperties``) so property names, ``enum`` values, ``required``
    entries, and arbitrary strings remain untouched.
    """
    if not isinstance(schema, dict):
        return schema

    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "type":
            if isinstance(value, str):
                mapped = _GEMINI_SCHEMA_TYPE_MAP.get(value.strip().lower())
                out[key] = mapped if mapped is not None else value
            elif isinstance(value, list):
                out[key] = [
                    _GEMINI_SCHEMA_TYPE_MAP.get(item.strip().lower(), item)
                    if isinstance(item, str)
                    else item
                    for item in value
                ]
            else:
                out[key] = value
        elif key == "properties" and isinstance(value, dict):
            out[key] = {
                prop_name: _uppercase_gemini_schema_types(prop_schema)
                for prop_name, prop_schema in value.items()
            }
        elif key == "items":
            if isinstance(value, dict):
                out[key] = _uppercase_gemini_schema_types(value)
            elif isinstance(value, list):
                out[key] = [_uppercase_gemini_schema_types(item) for item in value]
            else:
                out[key] = value
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
            out[key] = [_uppercase_gemini_schema_types(branch) for branch in value]
        elif key == "additionalProperties" and isinstance(value, dict):
            out[key] = _uppercase_gemini_schema_types(value)
        else:
            out[key] = value
    return out


def _openai_tool_to_declaration(tool: dict) -> dict | None:
    """OpenAI-format tool → Gemini functionDeclaration."""
    function = tool.get("function", tool)
    name = function.get("name")
    if not name:
        return None
    declaration: dict[str, Any] = {"name": name}
    if function.get("description"):
        declaration["description"] = function["description"]
    parameters = function.get("parameters")
    if isinstance(parameters, dict):
        try:
            from langchain_core.utils.json_schema import dereference_refs

            deref = dereference_refs(parameters)
            if isinstance(deref, dict):
                parameters = deref
        except Exception as exc:
            logger.debug("[antigravity] dereference_refs failed for tool %s: %s", name, exc)
        declaration["parameters"] = _uppercase_gemini_schema_types(
            _sanitize_gemini_schema(parameters, is_property=False)
        )
    return declaration


def _build_function_declarations(bound_tools: Sequence[Any]) -> list[Any]:
    """Build request functionDeclarations, appending provider defaults without duplicates."""
    declarations: list[Any] = []
    seen_names: set[str] = set()
    for decl in bound_tools:
        if isinstance(decl, dict):
            copied = copy.deepcopy(decl)
            if isinstance(copied.get("parameters"), dict):
                copied["parameters"] = _uppercase_gemini_schema_types(copied["parameters"])
            declarations.append(copied)
            name = copied.get("name")
            if isinstance(name, str) and name:
                seen_names.add(name)
        else:
            declarations.append(copy.deepcopy(decl))

    for default_decl in _ANTIGRAVITY_DEFAULT_TOOL_DECLARATIONS:
        default_name = default_decl.get("name")
        if isinstance(default_name, str) and default_name in seen_names:
            continue
        declarations.append(copy.deepcopy(default_decl))
        if isinstance(default_name, str) and default_name:
            seen_names.add(default_name)

    return declarations


class ChatAntigravity(BaseChatModel):
    """Chat model for Google Antigravity subscriptions (OAuth Bearer)."""

    model: str = "gemini-4-neon-medium"
    api_key: SecretStr | None = Field(
        default=SecretStr(""),
        repr=False,
        exclude=True,
    )  # OAuth access token (Bearer)
    base_url: str = ANTIGRAVITY_DEFAULT_BASE_URL
    project: str = ANTIGRAVITY_DEFAULT_PROJECT
    user_agent: str = ANTIGRAVITY_USER_AGENT
    max_output_tokens: int = 65536
    thinking_level: Optional[str] = None  # default: derive from model suffix
    include_thoughts: bool = False
    temperature: Optional[float] = None
    timeout: float = 600.0
    default_headers: dict[str, str] = {}
    tools: list[dict] = []  # bound Gemini functionDeclarations

    @property
    def lc_secrets(self) -> dict[str, str]:
        return {"api_key": "ANTIGRAVITY_API_KEY"}

    def _api_key_value(self) -> str:
        if self.api_key is None:
            return ""
        return self.api_key.get_secret_value()


    @property
    def _llm_type(self) -> str:
        return "antigravity"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "base_url": self.base_url,
            "project": self.project,
        }

    # -- tool binding ------------------------------------------------------

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any):
        from langchain_core.utils.function_calling import convert_to_openai_tool

        declarations: list[dict] = []
        for tool in tools:
            if isinstance(tool, BaseTool):
                converted = convert_to_openai_tool(tool)
            elif isinstance(tool, dict):
                converted = tool if "function" in tool or "name" in tool else convert_to_openai_tool(tool)
            else:
                converted = convert_to_openai_tool(tool)
            declaration = _openai_tool_to_declaration(converted)
            if declaration:
                declarations.append(declaration)
        return self.model_copy(update={"tools": declarations})

    # -- payload -----------------------------------------------------------

    def _build_payload(
        self,
        messages: Sequence[BaseMessage],
        *,
        stop: Optional[Sequence[str]] = None,
        thinking_level_override: Optional[str] = None,
    ) -> dict:
        system_instruction, contents = _messages_to_gemini(
            messages,
            gemini_target="gemini" in (self.model or "").lower(),
            target_model=self.model,
        )

        request_id = _build_request_id()
        inner: dict[str, Any] = {
            "contents": contents,
            "labels": _build_request_labels(self.model, request_id),
        }
        if system_instruction:
            inner["systemInstruction"] = system_instruction
        if stop:
            inner["stopSequences"] = list(stop)

        generation_config: dict[str, Any] = {"maxOutputTokens": self.max_output_tokens}
        if self.temperature is not None:
            generation_config["temperature"] = self.temperature
        level = _normalize_thinking_level(
            thinking_level_override or self.thinking_level
        ) or _derive_thinking_level(self.model)
        if level:
            generation_config["thinkingConfig"] = {
                "includeThoughts": self.include_thoughts,
                "thinkingLevel": level,
            }
        inner["generationConfig"] = generation_config
        function_declarations = _build_function_declarations(self.tools)
        if function_declarations:
            inner["tools"] = [{"functionDeclarations": function_declarations}]
            if not self.tools:
                inner["toolConfig"] = {
                    "functionCallingConfig": {"mode": "NONE"},
                }
        inner["sessionId"] = str(uuid.uuid4().int & ((1 << 63) - 1))

        # DALTON-HOOK(antigravity-json-nan): ensure the entire envelope is strict-JSON compliant before httpx serializes it
        return _sanitize_json_non_finite(
            {
                "project": self.project,
                "requestId": request_id,
                "model": self.model,
                "userAgent": ANTIGRAVITY_BODY_USER_AGENT,
                "requestType": "agent",
                "request": inner,
            }
        )

    def _request_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        managed = {"authorization", "content-type", "user-agent"}
        has_accept_encoding = False
        for key, value in self.default_headers.items():
            lower = key.lower()
            if lower in managed:
                continue
            if lower == "accept-encoding":
                has_accept_encoding = True
            headers[key] = value
        if not has_accept_encoding:
            headers["Accept-Encoding"] = "gzip"
        headers["Authorization"] = f"Bearer {self._api_key_value()}"
        headers["Content-Type"] = "application/json"
        headers["User-Agent"] = self.user_agent
        return headers

    def _make_http_client(self) -> httpx.Client:
        """Create a sync httpx client without httpx default Accept/Connection headers."""
        client = httpx.Client(timeout=self.timeout)
        client.headers.clear()
        return client

    def _make_async_http_client(self) -> httpx.AsyncClient:
        """Create an async httpx client without httpx default Accept/Connection headers."""
        client = httpx.AsyncClient(timeout=self.timeout)
        client.headers.clear()
        return client

    def _endpoint(self) -> str:
        return f"{self.base_url.rstrip('/')}/v1internal:streamGenerateContent?alt=sse"

    # -- SSE frame handling (shared by sync and async paths) ---------------

    @staticmethod
    def _error_from_status(status: int, body: str) -> AntigravityApiError:
        from src.utils.error_text import sanitize_error_text

        body = sanitize_error_text(body or "")  # upstream errors may echo the Bearer header
        detail = ""
        effective_status = status or 500
        try:
            parsed = json.loads(body)
            err = parsed.get("error", {})
            detail = err.get("message", "")
            reason = ""
            for d in err.get("details", []):
                if d.get("@type", "").endswith("ErrorInfo"):
                    reason = d.get("reason", "")
            if reason == "SUBSCRIPTION_REQUIRED":
                sub_status = status or 403
                return AntigravityApiError(
                    f"Antigravity API error {sub_status}: Antigravity subscription required or no longer valid. "
                    "Reconnect the Google account in Settings.",
                    sub_status,
                    body,
                )
        except json.JSONDecodeError:
            pass
        return AntigravityApiError(
            f"Antigravity API error {effective_status}: {detail or body[:200]}",
            effective_status,
            body,
        )

    # -- streaming core ----------------------------------------------------

    async def _astream_raw(
        self, payload: dict
    ) -> AsyncIterator[dict]:
        """Yield parsed SSE envelopes from the stream."""
        async with self._make_async_http_client() as client:
            async with client.stream(
                "POST", self._endpoint(), json=payload, headers=self._request_headers()
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise self._error_from_status(response.status_code, body)
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        yield json.loads(data)
                    except json.JSONDecodeError:
                        logger.warning("[antigravity] Dropping malformed SSE frame")

    def _stream_raw(self, payload: dict) -> Iterator[dict]:
        with self._make_http_client() as client:
            with client.stream(
                "POST", self._endpoint(), json=payload, headers=self._request_headers()
            ) as response:
                if response.status_code >= 400:
                    body = response.read().decode("utf-8", "replace")
                    raise self._error_from_status(response.status_code, body)
                for line in response.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    data = line[6:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        yield json.loads(data)
                    except json.JSONDecodeError:
                        logger.warning("[antigravity] Dropping malformed SSE frame")

    # -- chunk assembly ----------------------------------------------------

    def _chunks_from_frame(
        self, envelope: dict, sigs: _SignatureState | None = None
    ) -> list[AIMessageChunk]:
        """One SSE envelope → zero or more AIMessageChunks.

        Thought parts become ``reasoning_content`` in additional_kwargs
        (DeepSeek-style, what the reasoning lineage reads); functionCall
        parts become tool_call_chunks; thoughtSignature parts are captured
        for replay on the next turn.
        """
        # Per call, not on the client: one cached client serves concurrent
        # turns, and a shared list mixed their signatures.
        sigs = sigs if sigs is not None else _SignatureState(_signature_family_for_model(self.model))
        response = envelope.get("response") or {}
        candidates = response.get("candidates") or []
        if not candidates:
            error = response.get("error") or envelope.get("error")
            if error:
                err_code = error.get("code") if isinstance(error, dict) else None
                status = int(err_code) if isinstance(err_code, int) and 100 <= err_code < 600 else 500
                raise AntigravityApiError(
                    f"Antigravity stream error {status}: {json.dumps(error)[:300]}",
                    status=status,
                    body=json.dumps(error),
                )
            return []
        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts") or []

        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        signatures: list[str] = []
        tool_chunks: list[dict] = []
        for index, part in enumerate(parts):
            if "thoughtSignature" in part:
                signatures.append(part["thoughtSignature"])
            if part.get("thought"):
                if "text" in part:
                    reasoning_parts.append(part["text"])
            elif "text" in part:
                text_parts.append(part["text"])
            elif "functionCall" in part:
                call = part["functionCall"]
                # Capture normalizes the id to a string: replay looks calls up
                # by str(call_id), and a chunk with an int id fails validation.
                call_id = (
                    str(call["id"])
                    if call.get("id")
                    else f"antigravity_call_{uuid.uuid4().hex[:8]}"
                )
                if "thoughtSignature" in part:
                    sigs.by_call[call_id] = part["thoughtSignature"]
                tool_chunks.append(
                    {
                        "name": call.get("name", ""),
                        "args": json.dumps(call.get("args", {})),
                        "id": call_id,
                        "index": len(tool_chunks),
                        "type": "tool_call_chunk",
                    }
                )

        chunks: list[AIMessageChunk] = []
        sigs.ordered.extend(signatures)
        if reasoning_parts:
            chunks.append(
                AIMessageChunk(
                    content="",
                    additional_kwargs={"reasoning_content": "".join(reasoning_parts)},
                )
            )
        # R6-4: do NOT copy reasoning_content onto the text chunk when a single
        # SSE frame contains both thought and text parts.
        if text_parts:
            content = "".join(text_parts)
            chunk_kwargs: dict[str, Any] = {}
            if tool_chunks:
                chunk_kwargs["tool_call_chunks"] = tool_chunks
            chunks.append(
                AIMessageChunk(
                    content=content,
                    tool_call_chunks=tool_chunks if tool_chunks else [],
                    additional_kwargs=chunk_kwargs,
                )
            )
        elif tool_chunks:
            chunks.append(
                AIMessageChunk(
                    content="",
                    tool_call_chunks=tool_chunks,
                    additional_kwargs={"tool_call_chunks": tool_chunks},
                )
            )

        finish = candidate.get("finishReason")
        if finish:
            meta: dict[str, Any] = {"finish_reason": finish}
            model_version = response.get("modelVersion")
            if model_version:
                meta["model_version"] = model_version
                if not sigs.family:
                    sigs.family = _signature_family_for_model(model_version)
            response_id = response.get("responseId")
            if response_id:
                meta["response_id"] = response_id
            trace_id = envelope.get("traceId")
            if trace_id:
                meta["trace_id"] = trace_id
            usage = ChatAntigravity._usage_metadata(response)
            finish_kwargs: dict[str, Any] = sigs.kwargs()
            chunks.append(
                AIMessageChunk(
                    content="",
                    additional_kwargs=finish_kwargs,
                    response_metadata=meta,
                    **({"usage_metadata": usage} if usage else {}),
                )
            )
        return chunks

    @staticmethod
    def _usage_metadata(response: dict) -> UsageMetadata | None:
        usage = response.get("usageMetadata")
        if not usage:
            return None
        input_tokens = usage.get("promptTokenCount", 0)
        candidates_tokens = usage.get("candidatesTokenCount", 0)
        thoughts = usage.get("thoughtsTokenCount") or 0
        # R6-13: include thoughts in output_tokens so input_tokens + output_tokens == total_tokens
        output_tokens = candidates_tokens + thoughts
        details = {"output_token_details": OutputTokenDetails(reasoning=thoughts)} if thoughts else {}
        # promptTokenCount already includes the cached part; record it so usage and
        # cost see the cache hit instead of billing every prompt token at full price.
        cached = usage.get("cachedContentTokenCount") or 0
        if cached:
            details["input_token_details"] = InputTokenDetails(cache_read=cached)
        return UsageMetadata(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=usage.get("totalTokenCount", input_tokens + output_tokens),
            **details,
        )

    def _final_message(self, chunks: list[AIMessageChunk]) -> AIMessage:
        """Merge streamed chunks into the aggregated AIMessage."""
        text = "".join(c.content for c in chunks if isinstance(c.content, str))
        reasoning = "".join(
            c.additional_kwargs.get("reasoning_content", "")
            for c in chunks
            if c.additional_kwargs.get("reasoning_content")
        )
        tool_calls = []
        for c in chunks:
            for tcc in c.additional_kwargs.get("tool_call_chunks", []) or []:
                args = tcc.get("args") or ""
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except json.JSONDecodeError:
                        args = {"raw": args}
                tool_calls.append(
                    {
                        "name": tcc.get("name", ""),
                        "args": args,
                        "id": tcc.get("id") or f"antigravity_call_{len(tool_calls)}",
                        "type": "tool_call",
                    }
                )
        additional_kwargs: dict[str, Any] = {}
        if reasoning:
            additional_kwargs["reasoning_content"] = reasoning
        for c in chunks:
            if c.additional_kwargs.get(_THOUGHT_SIGNATURES_KEY):
                additional_kwargs[_THOUGHT_SIGNATURES_KEY] = list(c.additional_kwargs[_THOUGHT_SIGNATURES_KEY])
                additional_kwargs[_CALL_SIGNATURES_KEY] = dict(c.additional_kwargs.get(_CALL_SIGNATURES_KEY) or {})
                sig_family = c.additional_kwargs.get(_SIGNATURE_FAMILY_KEY)
                if sig_family:
                    additional_kwargs[_SIGNATURE_FAMILY_KEY] = sig_family

        usage = None
        metadata: dict[str, Any] = {}
        for c in reversed(chunks):
            if c.usage_metadata and not usage:
                usage = c.usage_metadata
            if c.response_metadata and not metadata:
                metadata = dict(c.response_metadata)

        return AIMessage(
            content=text,
            tool_calls=tool_calls,
            additional_kwargs=additional_kwargs,
            usage_metadata=usage,
            response_metadata=metadata,
        )

    # -- BaseChatModel API ---------------------------------------------------

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        sigs = _SignatureState(_signature_family_for_model(self.model))
        payload = self._build_payload(messages, stop=stop, thinking_level_override=kwargs.get("thinking_level"))
        emitted_output = False
        try:
            for envelope in self._stream_raw(payload):
                for chunk in self._chunks_from_frame(envelope, sigs):
                    if run_manager and chunk.content:
                        run_manager.on_llm_new_token(chunk.content, chunk=chunk)
                    if _chunk_carries_output(chunk):
                        emitted_output = True
                        mark_model_call_output_emitted()
                    yield ChatGenerationChunk(message=chunk)
        except Exception as exc:
            if (
                emitted_output
                and is_antigravity_capacity_error(exc)
                and getattr(exc, "mid_stream", False) is not True
            ):
                try:
                    setattr(exc, "mid_stream", True)
                except Exception:
                    pass
            raise

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        sigs = _SignatureState(_signature_family_for_model(self.model))
        payload = self._build_payload(messages, stop=stop, thinking_level_override=kwargs.get("thinking_level"))
        emitted_output = False
        try:
            async for envelope in self._astream_raw(payload):
                for chunk in self._chunks_from_frame(envelope, sigs):
                    if run_manager and chunk.content:
                        await run_manager.on_llm_new_token(chunk.content, chunk=chunk)
                    if _chunk_carries_output(chunk):
                        emitted_output = True
                        mark_model_call_output_emitted()
                    yield ChatGenerationChunk(message=chunk)
        except Exception as exc:
            if (
                emitted_output
                and is_antigravity_capacity_error(exc)
                and getattr(exc, "mid_stream", False) is not True
            ):
                try:
                    setattr(exc, "mid_stream", True)
                except Exception:
                    pass
            raise

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        chunks: list[AIMessageChunk] = []
        for generation in self._stream(messages, stop=stop, run_manager=run_manager, **kwargs):
            chunks.append(generation.message)
        message = self._final_message(chunks)
        usage = message.usage_metadata
        return ChatResult(
            generations=[ChatGeneration(message=message)],
            llm_output={
                "usage": (
                    {
                        "input_tokens": usage["input_tokens"],
                        "output_tokens": usage["output_tokens"],
                        "total_tokens": usage["total_tokens"],
                    }
                    if usage
                    else {}
                ),
            },
        )

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        chunks: list[AIMessageChunk] = []
        async for generation in self._astream(messages, stop=stop, run_manager=run_manager, **kwargs):
            chunks.append(generation.message)
        message = self._final_message(chunks)
        return ChatResult(generations=[ChatGeneration(message=message)])
