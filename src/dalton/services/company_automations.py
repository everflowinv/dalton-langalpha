"""Business logic, permissions, version checks, and history snapshots for AU1 automations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from src.dalton.access_tiers import is_internal_or_admin
from src.dalton.approved_via import ALLOWED_APPROVED_VIA, ApprovedVia  # noqa: F401 - re-exported
from src.dalton.autonomy.classification import AUTOMATION_SCOPES, AutomationScope
from src.dalton.company_identity import is_company_system_user
from src.dalton.database import company_automations as company_auto_db

if TYPE_CHECKING:
    from src.server.dependencies.principal import Principal


class AutomationVersionConflictError(ValueError):
    """Raised when ``expected_config_version`` does not match the locked row's ``config_version``."""


class AutomationHistoryCorruptError(ValueError):
    """Raised when a locked row's existing ``audit_history`` or version counters are inconsistent."""


class _UnsetType:
    """Sentinel distinguishing an omitted argument from an explicit ``None``."""


UNSET = _UnsetType()


@dataclass
class AutomationHistoryContext:
    """Per-operation history recording context propagated to the database layer."""

    record_history: bool = True
    actor_user_id: str | None | _UnsetType = UNSET
    action: str | None = None
    expected_config_version: int | None = None
    skip_if_unchanged: bool = False
    locked_row_reconciler: (
        Callable[[Mapping[str, Any], dict[str, Any], Any], Awaitable[None]] | None
    ) = None
    prelocked_pref_row: dict[str, Any] | None = None
    report_delivery_audit: dict[str, Any] | None = None
    post_save_notify_routes: Mapping[str, Sequence[str]] | None = None
    approved_via: ApprovedVia | None = None

    @property
    def has_explicit_actor(self) -> bool:
        """Return True when ``actor_user_id`` was explicitly bound (including ``None``)."""
        return not isinstance(self.actor_user_id, _UnsetType)

    @property
    def has_explicit_action(self) -> bool:
        """Return True when ``action`` was explicitly bound to a non-empty action name."""
        return isinstance(self.action, str) and bool(self.action.strip())


@dataclass
class FileCoalesceState:
    """State for coalescing two-step ``AutomationFile.commit`` operations into one version."""

    mode: str  # "create_pause", "update_action", or "single_file_op"
    has_action_step: bool = False
    step1_pre_row: dict[str, Any] | None = None
    step1_pref_row: dict[str, Any] | None = None
    prelocked_pref_row: dict[str, Any] | None = None


_HISTORY_CTX_VAR: ContextVar[AutomationHistoryContext | None] = ContextVar(
    "dalton_automation_history_ctx", default=None
)
_FILE_COALESCE_VAR: ContextVar[FileCoalesceState | None] = ContextVar(
    "dalton_automation_file_coalesce_ctx", default=None
)


def get_current_history_context() -> AutomationHistoryContext | None:
    """Return the active ``AutomationHistoryContext`` if one is set in the current task."""
    return _HISTORY_CTX_VAR.get()


def get_current_file_coalesce_state() -> FileCoalesceState | None:
    """Return the active ``FileCoalesceState`` if inside an ``AutomationFile`` coalesced save."""
    return _FILE_COALESCE_VAR.get()


@contextmanager
def automation_history_context(
    *,
    record_history: bool = True,
    actor_user_id: str | None | _UnsetType = UNSET,
    action: str | None = None,
    expected_config_version: int | None = None,
    skip_if_unchanged: bool | None = None,
    locked_row_reconciler: (
        Callable[[Mapping[str, Any], dict[str, Any], Any], Awaitable[None]] | None
    ) = None,
    prelocked_pref_row: dict[str, Any] | None = None,
    report_delivery_audit: dict[str, Any] | None = None,
    post_save_notify_routes: Mapping[str, Sequence[str]] | None = None,
    approved_via: ApprovedVia | None = None,
) -> Iterator[AutomationHistoryContext]:
    """Bind history recording parameters for the enclosed automation write call."""
    parent = _HISTORY_CTX_VAR.get()
    eff_expected = (
        expected_config_version
        if expected_config_version is not None
        else (parent.expected_config_version if parent is not None else None)
    )
    eff_actor = (
        actor_user_id
        if not isinstance(actor_user_id, _UnsetType)
        else (parent.actor_user_id if parent is not None else UNSET)
    )
    eff_action = (
        action
        if action is not None
        else (parent.action if parent is not None else None)
    )
    eff_skip_unchanged = (
        skip_if_unchanged
        if skip_if_unchanged is not None
        else (parent.skip_if_unchanged if parent is not None else False)
    )
    eff_prelocked_pref = (
        prelocked_pref_row
        if prelocked_pref_row is not None
        else (parent.prelocked_pref_row if parent is not None else None)
    )
    eff_report_audit = (
        report_delivery_audit
        if report_delivery_audit is not None
        else (parent.report_delivery_audit if parent is not None else None)
    )
    eff_post_save_routes = (
        post_save_notify_routes
        if post_save_notify_routes is not None
        else (parent.post_save_notify_routes if parent is not None else None)
    )
    eff_approved_via = (
        approved_via
        if approved_via is not None
        else (parent.approved_via if parent is not None else None)
    )
    parent_reconciler = parent.locked_row_reconciler if parent is not None else None
    if parent_reconciler is not None and locked_row_reconciler is not None:
        inner_reconciler = locked_row_reconciler

        async def _composed_locked_reconciler(
            locked_row: Mapping[str, Any],
            effective_kwargs: dict[str, Any],
            locked_conn: Any,
        ) -> None:
            await inner_reconciler(locked_row, effective_kwargs, locked_conn)
            await parent_reconciler(locked_row, effective_kwargs, locked_conn)

        eff_reconciler: (
            Callable[[Mapping[str, Any], dict[str, Any], Any], Awaitable[None]] | None
        ) = _composed_locked_reconciler
    else:
        eff_reconciler = (
            locked_row_reconciler
            if locked_row_reconciler is not None
            else parent_reconciler
        )
    ctx = AutomationHistoryContext(
        record_history=record_history,
        actor_user_id=eff_actor,
        action=eff_action,
        expected_config_version=eff_expected,
        skip_if_unchanged=eff_skip_unchanged,
        locked_row_reconciler=eff_reconciler,
        prelocked_pref_row=eff_prelocked_pref,
        report_delivery_audit=eff_report_audit,
        post_save_notify_routes=eff_post_save_routes,
        approved_via=eff_approved_via,
    )
    token = _HISTORY_CTX_VAR.set(ctx)
    try:
        yield ctx
    finally:
        _HISTORY_CTX_VAR.reset(token)


@contextmanager
def coalesce_file_create_pause(
    *,
    pause: bool,
    prelocked_pref_row: dict[str, Any] | None = None,
) -> Iterator[FileCoalesceState | None]:
    """Coalesce ``AutomationFile`` create + immediate pause into a single ``v1`` history entry."""
    if not pause and prelocked_pref_row is None:
        yield None
        return
    state = FileCoalesceState(
        mode="create_pause" if pause else "single_file_op",
        has_action_step=bool(pause),
        prelocked_pref_row=prelocked_pref_row,
    )
    token = _FILE_COALESCE_VAR.set(state)
    try:
        yield state
    finally:
        _FILE_COALESCE_VAR.reset(token)


@contextmanager
def coalesce_file_update_with_action(
    *,
    has_fields: bool,
    has_action: bool,
    prelocked_pref_row: dict[str, Any] | None = None,
) -> Iterator[FileCoalesceState | None]:
    """Coalesce ``AutomationFile`` field update + pause/resume into one version increment."""
    both = bool(has_fields and has_action)
    if not both and prelocked_pref_row is None:
        yield None
        return
    state = FileCoalesceState(
        mode="update_action" if both else "single_file_op",
        has_action_step=both,
        prelocked_pref_row=prelocked_pref_row,
    )
    token = _FILE_COALESCE_VAR.set(state)
    try:
        yield state
    finally:
        _FILE_COALESCE_VAR.reset(token)


def validate_expected_config_version(
    raw_value: Any,
    *,
    provided: bool = True,
) -> int | None:
    """Validate ``expected_config_version`` when supplied by a caller.

    Omitted values return ``None`` for backward compatibility. Any explicitly
    supplied value that is ``None``, boolean, non-integer, or ``< 1`` raises
    ``HTTPException(400)``.
    """
    if not provided:
        return None
    if isinstance(raw_value, bool) or not isinstance(raw_value, int) or raw_value < 1:
        raise HTTPException(
            status_code=400,
            detail="expected_config_version must be a positive integer",
        )
    return raw_value


def extract_expected_config_version(body: Any) -> int | None:
    """Extract and validate optional ``expected_config_version`` from a model or mapping."""
    if body is None or type(body).__name__ in ("Body", "FieldInfo"):
        return None
    if isinstance(body, BaseModel):
        if "expected_config_version" not in body.model_fields_set:
            return None
        return validate_expected_config_version(
            getattr(body, "expected_config_version", None),
            provided=True,
        )
    if isinstance(body, Mapping):
        if "expected_config_version" not in body:
            return None
        return validate_expected_config_version(
            body.get("expected_config_version"),
            provided=True,
        )
    raise HTTPException(
        status_code=400,
        detail="expected_config_version must be a positive integer",
    )

ALLOWED_AUTOMATION_SNAPSHOT_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "desired_status",
    "trigger_type",
    "cron_expression",
    "once_run_at",
    "trigger_config",
    "timezone",
    "instruction",
    "workspace_id",
    "llm_model",
    "reasoning_effort",
    "additional_context",
    "thread_strategy",
    "conversation_thread_id",
    "max_failures",
    "notify_enabled",
    "notify_routes",
    "delivery_config",
)

ALLOWED_AUTOMATION_SNAPSHOT_FIELD_SET: frozenset[str] = frozenset(
    ALLOWED_AUTOMATION_SNAPSHOT_FIELDS
)

AUDITED_METADATA_CHANGE_FIELDS: tuple[str, ...] = ("watchlist_owner_user_id",)

_SENSITIVE_NESTED_KEYS: frozenset[str] = frozenset(
    {
        "metadata",
        "pre_company_migration",
        "company_migration",
        "company_migration_batches",
        "created_secrets",
        "preexisting_verified_secrets",
        "vault_source_user_id",
        "legacy_notify_owner_user_id",
        "secret",
        "secrets",
        "secret_value",
        "encrypted_value",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "bot_token",
        "password",
        "credential",
        "credentials",
        "authorization",
        "webhook_secret",
    }
)


class AutomationFieldChangeResponse(BaseModel):
    """Sanitized before/after value pair for a single versioned configuration field."""

    model_config = ConfigDict(extra="ignore")

    old: Any = None
    new: Any = None


class AutomationHistoryEntryResponse(BaseModel):
    """Explicit response model for a single modification history entry."""

    model_config = ConfigDict(extra="ignore")

    version: int
    prev_version: int | None = None
    restored_from_version: int | None = None
    actor_user_id: str | None = None
    changed_at: str | None = None
    action: str
    approved_via: ApprovedVia | None = None
    changes: dict[str, AutomationFieldChangeResponse] = Field(default_factory=dict)
    snapshot: dict[str, Any] = Field(default_factory=dict)


class AutomationHistoryResponse(BaseModel):
    """Paginated read-only modification history for an automation."""

    model_config = ConfigDict(extra="ignore")

    automation_id: str
    scope: str
    engine_kind: Literal["agent", "script"] = "agent"
    config_version: int
    active_version: int
    entries: list[AutomationHistoryEntryResponse] = Field(default_factory=list)
    total: int
    limit: int
    offset: int


def _scrub_nested_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            key_lower = key_str.strip().lower()
            if (
                key_lower in _SENSITIVE_NESTED_KEYS
                or "secret" in key_lower
                or "token" in key_lower
                or "password" in key_lower
                or "credential" in key_lower
            ):
                continue
            cleaned[key_str] = _scrub_nested_value(v)
        return cleaned
    if isinstance(value, list):
        return [_scrub_nested_value(item) for item in value]
    return value


def sanitize_automation_snapshot(raw_snapshot: Any) -> dict[str, Any]:
    """Keep only §2.1.3 allowed configuration fields and strip nested secrets/metadata."""
    if not isinstance(raw_snapshot, Mapping):
        return {}
    sanitized: dict[str, Any] = {}
    for field_name in ALLOWED_AUTOMATION_SNAPSHOT_FIELDS:
        if field_name not in raw_snapshot:
            continue
        val = raw_snapshot[field_name]
        if field_name in (
            "trigger_config",
            "additional_context",
            "notify_routes",
            "delivery_config",
        ):
            val = _scrub_nested_value(val)
        sanitized[field_name] = val
    return sanitized


def sanitize_automation_changes(
    raw_changes: Any,
) -> dict[str, AutomationFieldChangeResponse]:
    """Keep §2.1.3 allowed configuration fields and audited metadata bindings in ``changes``."""
    if not isinstance(raw_changes, Mapping):
        return {}
    sanitized: dict[str, AutomationFieldChangeResponse] = {}
    for field_name in (*ALLOWED_AUTOMATION_SNAPSHOT_FIELDS, *AUDITED_METADATA_CHANGE_FIELDS):
        if field_name not in raw_changes:
            continue
        entry = raw_changes[field_name]
        if isinstance(entry, Mapping):
            old_val = _scrub_nested_value(entry.get("old"))
            new_val = _scrub_nested_value(entry.get("new"))
        else:
            old_val = None
            new_val = _scrub_nested_value(entry)
        sanitized[field_name] = AutomationFieldChangeResponse(old=old_val, new=new_val)
    return sanitized


def resolve_desired_status_for_snapshot(
    row: Mapping[str, Any],
    *,
    explicit_desired_status: str | None = None,
) -> str:
    """Resolve snapshot ``desired_status`` strictly to ``'active'`` or ``'paused'``."""
    if explicit_desired_status in ("active", "paused"):
        return explicit_desired_status
    raw_status = str(row.get("status") or "active").strip().lower()
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    if raw_status == "paused":
        return "paused"
    if raw_status == "active":
        return "active"
    if raw_status == "executing":
        return "paused" if bool(meta.get("paused_by_user")) else "active"
    raw_history = row.get("audit_history")
    active_ver = row.get("active_version")
    if isinstance(raw_history, list) and raw_history:
        for item in reversed(raw_history):
            if not isinstance(item, Mapping):
                continue
            if active_ver is not None and item.get("version") != active_ver:
                continue
            snap = item.get("snapshot")
            if isinstance(snap, Mapping) and snap.get("desired_status") in (
                "active",
                "paused",
            ):
                return str(snap["desired_status"])
        for item in reversed(raw_history):
            if not isinstance(item, Mapping):
                continue
            snap = item.get("snapshot")
            if isinstance(snap, Mapping) and snap.get("desired_status") in (
                "active",
                "paused",
            ):
                return str(snap["desired_status"])
    if bool(meta.get("paused_by_user")):
        return "paused"
    return "active"


def build_automation_config_snapshot(
    row: Mapping[str, Any],
    *,
    desired_status: str | None = None,
    once_run_at: str | None = None,
    notify_enabled: bool = False,
    notify_routes: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Construct a complete 18-field §2.1.3 configuration snapshot from ``row``."""
    eff_desired = resolve_desired_status_for_snapshot(
        row, explicit_desired_status=desired_status
    )
    trigger_type = str(row.get("trigger_type") or "cron").strip() or "cron"
    eff_once_run_at = once_run_at if trigger_type == "once" else None
    ws_raw = row.get("workspace_id")
    ws_str = str(ws_raw).strip() if ws_raw is not None and str(ws_raw).strip() else None
    conv_raw = row.get("conversation_thread_id")
    conv_str = (
        str(conv_raw).strip()
        if conv_raw is not None and str(conv_raw).strip()
        else None
    )
    raw_trigger_cfg = row.get("trigger_config")
    trigger_cfg = dict(raw_trigger_cfg) if isinstance(raw_trigger_cfg, Mapping) else {}
    raw_add_ctx = row.get("additional_context")
    if isinstance(raw_add_ctx, Mapping):
        add_ctx: Any = dict(raw_add_ctx)
    elif isinstance(raw_add_ctx, list):
        add_ctx = list(raw_add_ctx)
    else:
        add_ctx = None
    raw_delivery = row.get("delivery_config")
    delivery_cfg = dict(raw_delivery) if isinstance(raw_delivery, Mapping) else {}
    routes_list = [
        str(t).strip()
        for t in (notify_routes or [])
        if isinstance(t, str) and str(t).strip()
    ]
    try:
        max_failures = int(
            3 if row.get("max_failures") is None else row.get("max_failures")
        )
    except (TypeError, ValueError):
        max_failures = 3

    raw_snapshot: dict[str, Any] = {
        "name": str(row.get("name") or ""),
        "description": (
            str(row["description"]) if row.get("description") is not None else None
        ),
        "desired_status": eff_desired,
        "trigger_type": trigger_type,
        "cron_expression": (
            str(row["cron_expression"])
            if row.get("cron_expression") is not None
            else None
        ),
        "once_run_at": eff_once_run_at,
        "trigger_config": trigger_cfg,
        "timezone": str(row.get("timezone") or "UTC"),
        "instruction": str(row.get("instruction") or ""),
        "workspace_id": ws_str,
        "llm_model": (
            str(row["llm_model"]) if row.get("llm_model") is not None else None
        ),
        "reasoning_effort": (
            str(row["reasoning_effort"])
            if row.get("reasoning_effort") is not None
            else None
        ),
        "additional_context": add_ctx,
        "thread_strategy": str(row.get("thread_strategy") or "new"),
        "conversation_thread_id": conv_str,
        "max_failures": max_failures,
        "notify_enabled": bool(notify_enabled),
        "notify_routes": routes_list,
        "delivery_config": delivery_cfg,
    }
    return sanitize_automation_snapshot(raw_snapshot)


def _same_instant_iso(old_val: Any, new_val: Any) -> bool:
    if not isinstance(old_val, str) or not isinstance(new_val, str):
        return False
    try:
        dt_old = datetime.fromisoformat(old_val.strip())
        dt_new = datetime.fromisoformat(new_val.strip())
    except ValueError:
        return False
    if (
        dt_old.tzinfo is not None
        and dt_old.utcoffset() is not None
        and dt_new.tzinfo is not None
        and dt_new.utcoffset() is not None
    ):
        return dt_old.astimezone(UTC) == dt_new.astimezone(UTC)
    return False


def compute_snapshot_changes(
    pre_snapshot: Mapping[str, Any],
    post_snapshot: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Compute field-level ``{old, new}`` diff across the 18 allowed snapshot fields."""
    changes: dict[str, dict[str, Any]] = {}
    for field_name in ALLOWED_AUTOMATION_SNAPSHOT_FIELDS:
        old_val = pre_snapshot.get(field_name)
        new_val = post_snapshot.get(field_name)
        if old_val != new_val:
            if field_name == "once_run_at" and _same_instant_iso(old_val, new_val):
                continue
            changes[field_name] = {"old": old_val, "new": new_val}
    return changes


def validate_existing_history_state(row: Mapping[str, Any]) -> None:
    """Validate that a locked row's version counters and ``audit_history`` are consistent.

    Raises ``AutomationHistoryCorruptError`` instead of silently overwriting
    when ``config_version > 1`` has an empty ``audit_history`` or when existing
    history entries are missing/corrupt for ``active_version``.
    """
    raw_cv = row.get("config_version")
    raw_av = row.get("active_version")
    if (
        isinstance(raw_cv, bool)
        or not isinstance(raw_cv, int)
        or raw_cv < 1
        or isinstance(raw_av, bool)
        or not isinstance(raw_av, int)
        or raw_av < 1
        or raw_av > raw_cv
    ):
        raise AutomationHistoryCorruptError(
            f"Corrupt automation version state: config_version={raw_cv!r}, active_version={raw_av!r}"
        )

    raw_history = row.get("audit_history")
    if not isinstance(raw_history, list):
        raise AutomationHistoryCorruptError(
            "Corrupt automation history: audit_history is not a list"
        )

    if len(raw_history) == 0:
        if raw_cv != 1 or raw_av != 1:
            raise AutomationHistoryCorruptError(
                f"Corrupt automation history: empty audit_history with config_version={raw_cv}, active_version={raw_av}"
            )
        return

    seen_versions: set[int] = set()
    active_entry: Mapping[str, Any] | None = None
    for item in raw_history:
        if not isinstance(item, Mapping):
            raise AutomationHistoryCorruptError(
                "Corrupt automation history: entry is not an object"
            )
        ver = item.get("version")
        if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
            raise AutomationHistoryCorruptError(
                f"Corrupt automation history: invalid entry version {ver!r}"
            )
        if ver in seen_versions:
            raise AutomationHistoryCorruptError(
                f"Corrupt automation history: duplicate version {ver}"
            )
        seen_versions.add(ver)
        snap = item.get("snapshot")
        if not isinstance(snap, Mapping):
            raise AutomationHistoryCorruptError(
                f"Corrupt automation history: version {ver} missing snapshot object"
            )
        if ver == raw_av:
            active_entry = item

    if max(seen_versions) != raw_cv:
        raise AutomationHistoryCorruptError(
            f"Corrupt automation history: max entry version {max(seen_versions)} != config_version {raw_cv}"
        )
    if active_entry is None:
        raise AutomationHistoryCorruptError(
            f"Corrupt automation history: active_version {raw_av} not found in audit_history"
        )
    active_snap = active_entry.get("snapshot")
    if (
        not isinstance(active_snap, Mapping)
        or "name" not in active_snap
        or "trigger_type" not in active_snap
    ):
        raise AutomationHistoryCorruptError(
            f"Corrupt automation history: active_version {raw_av} snapshot is incomplete"
        )
    if "desired_status" in active_snap and active_snap.get("desired_status") not in (
        "active",
        "paused",
    ):
        raise AutomationHistoryCorruptError(
            f"Corrupt automation history: invalid desired_status {active_snap.get('desired_status')!r}"
        )


def _parse_history_entry(raw_entry: Any) -> AutomationHistoryEntryResponse | None:
    if not isinstance(raw_entry, Mapping):
        return None
    raw_ver = raw_entry.get("version")
    try:
        version = int(raw_ver)
    except (TypeError, ValueError):
        return None
    if version < 1:
        return None

    def _opt_int(val: Any) -> int | None:
        if val is None:
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    changed_raw = raw_entry.get("changed_at")
    changed_at = (
        changed_raw.isoformat()
        if hasattr(changed_raw, "isoformat")
        else (str(changed_raw) if changed_raw is not None else None)
    )
    actor_raw = raw_entry.get("actor_user_id")
    actor_user_id = str(actor_raw) if actor_raw is not None else None
    action = str(raw_entry.get("action") or "update")
    raw_approved_via = raw_entry.get("approved_via")
    approved_via_val: ApprovedVia | None = None
    if isinstance(raw_approved_via, str):
        cleaned_via = raw_approved_via.strip()
        if cleaned_via in ALLOWED_APPROVED_VIA:
            approved_via_val = cast(ApprovedVia, cleaned_via)

    return AutomationHistoryEntryResponse(
        version=version,
        prev_version=_opt_int(raw_entry.get("prev_version")),
        restored_from_version=_opt_int(raw_entry.get("restored_from_version")),
        actor_user_id=actor_user_id,
        changed_at=changed_at,
        action=action,
        approved_via=approved_via_val,
        changes=sanitize_automation_changes(raw_entry.get("changes")),
        snapshot=sanitize_automation_snapshot(raw_entry.get("snapshot")),
    )


def apply_company_notify_representation(
    resp: Any,
    raw_row: Mapping[str, Any] | None = None,
) -> None:
    """Populate row-backed notify fields on a company automation without caller preferences.

    Database constraint ``automations_company_notify_mode_check`` requires every
    ``scope = 'company'`` row to use ``notify_storage_mode = 'task_row'``.
    """
    from src.dalton.notify.dispatch import (
        classify_automation_for_notify,
        is_excluded_automation_for_notify,
    )

    auto_probe = {
        "name": getattr(resp, "name", None),
        "metadata": getattr(resp, "metadata", None),
    }
    classification = classify_automation_for_notify(auto_probe)
    if classification is not None:
        cat: str | None = classification.category
    elif is_excluded_automation_for_notify(auto_probe):
        cat = None
    else:
        cat = "custom"

    storage_mode = str(
        (raw_row or {}).get("notify_storage_mode")
        if isinstance(raw_row, Mapping) and raw_row.get("notify_storage_mode") is not None
        else getattr(resp, "notify_storage_mode", None) or ""
    ).strip()
    if storage_mode != "task_row":
        raise ValueError(
            f"Company automations require notify_storage_mode='task_row', got {storage_mode!r}"
        )

    raw_enabled = (
        raw_row.get("notify_enabled")
        if isinstance(raw_row, Mapping) and "notify_enabled" in raw_row
        else getattr(resp, "notify_enabled", True)
    )
    enabled = bool(True if raw_enabled is None else raw_enabled)
    raw_routes = (
        raw_row.get("notify_routes")
        if isinstance(raw_row, Mapping) and "notify_routes" in raw_row
        else getattr(resp, "notify_routes", None)
    )
    route_targets = (
        [
            str(t).strip()
            for t in raw_routes
            if isinstance(t, str) and str(t).strip()
        ]
        if isinstance(raw_routes, Sequence)
        and not isinstance(raw_routes, (str, bytes))
        else []
    )

    setattr(resp, "notify_storage_mode", "task_row")
    setattr(resp, "dalton_notify_category", cat)
    setattr(resp, "dalton_notify_effective", enabled if cat is not None else None)
    setattr(resp, "dalton_notify_source", "task_row" if cat is not None else None)
    setattr(
        resp,
        "dalton_notify_route_targets",
        route_targets if cat is not None else None,
    )


async def require_company_scope_read_access(principal: Principal) -> None:
    """Allow reading ``scope=company`` only for human internal/admin callers without computer_id."""
    if principal.computer_id is not None:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not await is_internal_or_admin(principal.user_id):
        raise HTTPException(status_code=403, detail="Forbidden")


def agent_needs_attention(item: Any) -> bool:
    """Mirror frontend ``needsAttention`` for cross-page ``status=attention`` reads."""
    if getattr(item, "status", None) == "paused":
        return False
    last = getattr(item, "last_execution", None)
    last_status = getattr(last, "status", None) if last is not None else None
    is_waiting = last_status == "waiting"
    is_running = (not is_waiting) and (
        getattr(item, "status", None) == "executing"
        or last_status in ("running", "pending")
    )
    if is_running:
        return False
    dismissed = bool(getattr(last, "dismissed_at", None)) if last is not None else False
    if not dismissed:
        if getattr(item, "status", None) == "disabled":
            return True
        if last is not None:
            if last_status in ("failed", "timeout"):
                return True
            if last_status == "completed":
                summary = getattr(last, "delivery_summary", None)
                d_status = (
                    summary.get("status")
                    if isinstance(summary, Mapping)
                    else getattr(summary, "status", None)
                )
                if d_status in ("failed", "partial_failed"):
                    return True
    report_warn = str(getattr(item, "report_delivery_warning", None) or "").strip()
    route_warn = str(getattr(item, "route_warning", None) or "").strip()
    return bool(report_warn or route_warn)


def populate_report_delivery_warnings(items: Sequence[Any]) -> None:
    """Attach pure-Python missing ``report_profile`` warnings to agent items."""
    from src.dalton.services.report_delivery import build_missing_report_profile_warning

    for item in items:
        if getattr(item, "engine_kind", "agent") != "agent":
            continue
        if getattr(item, "report_delivery_warning", None):
            continue
        warning = build_missing_report_profile_warning(
            getattr(item, "instruction", None),
            getattr(item, "metadata", None),
        )
        if warning:
            item.report_delivery_warning = warning


async def populate_report_and_route_warnings(items: Sequence[Any]) -> None:
    """Attach both missing ``report_profile`` warnings and recomputed ``route_warning`` on read paths."""
    if not items:
        return
    populate_report_delivery_warnings(items)
    from src.dalton.services.report_delivery import populate_route_warnings

    await populate_route_warnings(items)


async def list_automations_for_scope(
    principal: Principal,
    *,
    scope: AutomationScope,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_deleted: bool = False,
):
    """Read-only scoped automation listing enforcing company/computer boundaries."""
    from src.dalton.notify.dispatch import populate_automation_notify_state
    from src.dalton.services.execution_delivery_status import (
        enrich_automations_with_delivery_summary,
    )
    from src.server.models.automation import AutomationResponse, AutomationsListResponse

    if scope not in AUTOMATION_SCOPES:
        raise HTTPException(status_code=422, detail=f"Invalid scope: {scope!r}")

    if scope == "company":
        await require_company_scope_read_access(principal)
        from src.dalton.services.company_task_read import list_company_automations

        return await list_company_automations(
            principal,
            status=status,
            limit=limit,
            offset=offset,
            include_deleted=include_deleted,
        )

    if status == "attention" and not include_deleted:
        from src.dalton.llm.model_prefs import resolve_dalton_notify_enabled
        from src.dalton.services.report_delivery import report_skill_sql_regex

        report_skill_regex = report_skill_sql_regex()
        try:
            include_route_candidates = await resolve_dalton_notify_enabled(principal.user_id)
        except Exception:
            include_route_candidates = False

        rows = await company_auto_db.list_scope_attention_candidates_db(
            scope=scope,
            caller_user_id=principal.user_id,
            computer_id=principal.computer_id,
            include_route_warning_candidates=include_route_candidates,
            report_skill_regex=report_skill_regex,
        )
        if not rows:
            return AutomationsListResponse(automations=[], total=0, truncated=False)
        items = [AutomationResponse.model_validate(r) for r in rows]
        await populate_automation_notify_state(principal.user_id, items)
        await enrich_automations_with_delivery_summary(items)
        await populate_report_and_route_warnings(items)
        filtered = [item for item in items if agent_needs_attention(item)]
        cap = company_auto_db.ATTENTION_MAX_RESULTS
        truncated = len(filtered) > cap
        result = filtered[:cap]
        return AutomationsListResponse(
            automations=result,
            total=len(result),
            truncated=truncated,
        )

    rows, total = await company_auto_db.list_automations_for_scope_db(
        scope=scope,
        caller_user_id=principal.user_id,
        status=status,
        limit=limit,
        offset=offset,
        computer_id=principal.computer_id,
        include_deleted=include_deleted,
    )
    items = [AutomationResponse.model_validate(r) for r in rows]
    await populate_automation_notify_state(principal.user_id, items)
    await enrich_automations_with_delivery_summary(items)
    if not include_deleted:
        await populate_report_and_route_warnings(items)
    return AutomationsListResponse(automations=items, total=total)


async def get_automation_modification_history(
    principal: Principal,
    automation_id: str,
    *,
    limit: int = 50,
    offset: int = 0,
) -> AutomationHistoryResponse:
    """Read-only version history for an automation; never seeds or mutates DB state."""
    from src.dalton.services.company_task_read import (
        InvalidAutomationId,
        get_script_modification_history,
        parse_automation_read_id,
    )

    try:
        parsed = parse_automation_read_id(automation_id)
    except InvalidAutomationId as exc:
        raise HTTPException(status_code=422, detail="Invalid automation id") from exc
    if parsed.kind == "script":
        return await get_script_modification_history(
            principal,
            str(parsed.job_key),
            limit=limit,
            offset=offset,
        )

    row = await company_auto_db.get_automation_history_row(automation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Automation not found")

    owner_id = str(row.get("user_id") or "").strip()
    row_scope = str(row.get("scope") or "personal").strip() or "personal"
    if row_scope == "company" or is_company_system_user(owner_id):
        row_scope = "company"
        await require_company_scope_read_access(principal)
    else:
        if owner_id != principal.user_id:
            raise HTTPException(status_code=403, detail="Forbidden")

    raw_history = row.get("audit_history")
    parsed_entries: list[AutomationHistoryEntryResponse] = []
    if isinstance(raw_history, list):
        for item in raw_history:
            parsed = _parse_history_entry(item)
            if parsed is not None:
                parsed_entries.append(parsed)

    parsed_entries.sort(key=lambda entry: entry.version, reverse=True)
    total = len(parsed_entries)
    page_entries = parsed_entries[offset : offset + limit]

    return AutomationHistoryResponse(
        automation_id=str(row["automation_id"]),
        scope=row_scope,
        engine_kind="agent",
        config_version=int(row.get("config_version") or 1),
        active_version=int(row.get("active_version") or 1),
        entries=page_entries,
        total=total,
        limit=limit,
        offset=offset,
    )


_resolve_effective_once_run_at = company_auto_db._resolve_effective_once_run_at


async def update_company_automation_notify(
    principal: Principal,
    automation_id: str,
    *,
    notify_enabled: bool | None = None,
    notify_routes: Sequence[str] | None = None,
    expected_config_version: int | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Admin-only update of ``notify_enabled`` / ``notify_routes`` on a company agent or script."""
    from datetime import UTC, datetime

    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    from src.dalton.access_tiers import get_primary_admin_user_id, get_user_tier
    from src.dalton.database import company_data_tasks as company_data_db
    from src.dalton.llm.model_prefs import is_valid_dalton_notify_target
    from src.dalton.services.company_agent_writes import assert_locked_company_agent
    from src.dalton.services.company_script_writes import (
        _assert_migration_writable,
        _require_manifest_job,
        _script_history_or_refuse,
    )
    from src.dalton.services.company_task_read import (
        ALLOWED_SCRIPT_SNAPSHOT_FIELDS,
        InvalidAutomationId,
        parse_automation_read_id,
    )
    from src.server.database.automation import AUTOMATION_COLUMNS
    from src.server.database.pool import get_db_connection
    from src.server.database.user import invalidate_user_prefs_cache

    if principal.computer_id is not None or is_company_system_user(principal.user_id):
        raise HTTPException(status_code=403, detail="Forbidden")
    if await get_user_tier(principal.user_id) != "admin":
        raise HTTPException(
            status_code=403,
            detail="仅管理员可修改公司公共任务的推送设置",
        )
    if notify_enabled is None and notify_routes is None:
        raise HTTPException(
            status_code=400,
            detail="请提供需要更新的推送开关或接收目标",
        )

    cleaned_routes: list[str] | None = None
    if notify_routes is not None:
        seen: set[str] = set()
        cleaned_routes = []
        for raw_t in notify_routes:
            if not isinstance(raw_t, str):
                raise HTTPException(status_code=400, detail="推送目标格式无效")
            tgt = raw_t.strip()
            if not tgt:
                continue
            if not is_valid_dalton_notify_target(tgt):
                raise HTTPException(
                    status_code=400,
                    detail=f"不支持的推送目标格式：{tgt}",
                )
            if tgt not in seen:
                seen.add(tgt)
                cleaned_routes.append(tgt)
        if len(cleaned_routes) > 20:
            raise HTTPException(status_code=400, detail="单个任务最多配置 20 个推送目标")

    if expected_config_version is not None:
        validated_ver = validate_expected_config_version(
            expected_config_version, provided=True
        )
        if validated_ver is None:
            raise HTTPException(
                status_code=400,
                detail="expected_config_version must be a positive integer",
            )
    else:
        validated_ver = None

    try:
        parsed = parse_automation_read_id(automation_id)
    except InvalidAutomationId as exc:
        raise HTTPException(status_code=422, detail="Invalid automation id") from exc

    actor_uid = str(principal.user_id).strip()

    if parsed.kind == "script":
        job_key = str(parsed.job_key)
        _require_manifest_job(job_key)
        pm_to_invalidate: str | None = None
        async with get_db_connection(conn) as db_conn, db_conn.transaction():
            locked = await company_data_db.lock_script_def_for_update(
                job_key, conn=db_conn
            )
            if locked is None or locked.get("deleted_at") is not None:
                raise HTTPException(status_code=404, detail="Automation not found")
            _assert_migration_writable(locked.get("migration_state"))
            history = _script_history_or_refuse(locked)
            current_ver = int(locked["config_version"])
            if validated_ver is not None and current_ver != validated_ver:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "config_version conflict: "
                        f"expected {validated_ver}, found {current_ver}"
                    ),
                )
            storage_mode = str(locked.get("notify_storage_mode") or "legacy").strip()
            old_enabled = bool(locked.get("notify_enabled"))
            new_enabled = old_enabled if notify_enabled is None else bool(notify_enabled)
            raw_old_routes = locked.get("notify_routes")
            old_routes = (
                [
                    str(t).strip()
                    for t in raw_old_routes
                    if isinstance(t, str) and str(t).strip()
                ]
                if isinstance(raw_old_routes, list)
                else []
            )
            routes_inherited = False
            if storage_mode == "legacy":
                from src.dalton.autonomy.system_jobs import (
                    _read_pm_data_notify_routes_map,
                    _write_pm_data_task_notify_route_in_tx,
                )

                pm_routes_map = await _read_pm_data_notify_routes_map(conn=db_conn)
                if job_key in pm_routes_map:
                    old_routes = list(pm_routes_map[job_key])
                elif cleaned_routes is None:
                    # Inherited (data_task/default) routes: keep the snapshot as "inherit" (None), not [].
                    routes_inherited = True
                new_routes = old_routes if cleaned_routes is None else list(cleaned_routes)
                if cleaned_routes is not None and new_routes != old_routes:
                    pm_uid = await get_primary_admin_user_id()
                    if not pm_uid:
                        raise HTTPException(
                            status_code=500,
                            detail="未配置管理员账号，无法更新数据任务推送目标",
                        )
                    await _write_pm_data_task_notify_route_in_tx(
                        db_conn,
                        pm_user_id=pm_uid,
                        job_key=job_key,
                        notify_routes=new_routes,
                    )
                    pm_to_invalidate = pm_uid
            else:
                new_routes = old_routes if cleaned_routes is None else list(cleaned_routes)

            changes: dict[str, dict[str, Any]] = {}
            if new_enabled != old_enabled:
                changes["notify_enabled"] = {"old": old_enabled, "new": new_enabled}
            if new_routes != old_routes:
                changes["notify_routes"] = {"old": old_routes, "new": new_routes}

            if not changes:
                return {
                    "ok": True,
                    "automation_id": f"data:{job_key}",
                    "dalton_notify_effective": new_enabled,
                    "dalton_notify_route_targets": new_routes,
                    "config_version": current_ver,
                }

            new_ver = current_ver + 1
            snap_values = {
                "enabled": bool(locked["enabled"]),
                "paused_by_user": bool(locked["paused_by_user"]),
                "notify_routes": None if routes_inherited else list(new_routes),
                "cron_expr": str(locked["cron_expr"]).strip(),
                "timezone": str(locked["timezone"]).strip(),
                "notify_enabled": new_enabled,
                "notify_storage_mode": locked.get("notify_storage_mode"),
            }
            entry = {
                "version": new_ver,
                "prev_version": int(locked["active_version"]),
                "actor_user_id": actor_uid,
                "changed_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "action": "update",
                "changes": changes,
                "snapshot": {
                    k: snap_values[k] for k in ALLOWED_SCRIPT_SNAPSHOT_FIELDS
                },
            }
            async with db_conn.cursor() as cur:
                if storage_mode == "task_row":
                    await cur.execute(
                        """
                        UPDATE dalton_data_task_defs
                        SET notify_enabled = %s,
                            notify_routes = %s,
                            config_version = %s,
                            active_version = %s,
                            updated_by = %s,
                            audit_history = %s,
                            updated_at = NOW()
                        WHERE job_key = %s AND config_version = %s
                        """,
                        (
                            new_enabled,
                            Jsonb(new_routes),
                            new_ver,
                            new_ver,
                            actor_uid,
                            Jsonb([*history, entry]),
                            job_key,
                            current_ver,
                        ),
                    )
                else:
                    await cur.execute(
                        """
                        UPDATE dalton_data_task_defs
                        SET notify_enabled = %s,
                            config_version = %s,
                            active_version = %s,
                            updated_by = %s,
                            audit_history = %s,
                            updated_at = NOW()
                        WHERE job_key = %s AND config_version = %s
                        """,
                        (
                            new_enabled,
                            new_ver,
                            new_ver,
                            actor_uid,
                            Jsonb([*history, entry]),
                            job_key,
                            current_ver,
                        ),
                    )
                if cur.rowcount != 1:
                    raise HTTPException(
                        status_code=409,
                        detail=f"config_version conflict: expected {current_ver}",
                    )
        if pm_to_invalidate:
            try:
                await invalidate_user_prefs_cache(pm_to_invalidate)
            except Exception:
                pass
        return {
            "ok": True,
            "automation_id": f"data:{job_key}",
            "dalton_notify_effective": new_enabled,
            "dalton_notify_route_targets": new_routes,
            "config_version": new_ver,
        }

    agent_id = str(parsed.agent_id)
    async with get_db_connection(conn) as db_conn, db_conn.transaction():
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {AUTOMATION_COLUMNS}, audit_history
                FROM automations
                WHERE automation_id = %s::uuid
                FOR UPDATE
                """,
                (agent_id,),
            )
            locked_row = await cur.fetchone()
        if not locked_row:
            raise HTTPException(status_code=404, detail="Automation not found")
        assert_locked_company_agent(locked_row)

        old_enabled = bool(
            True
            if locked_row.get("notify_enabled") is None
            else locked_row.get("notify_enabled")
        )
        raw_old_routes = locked_row.get("notify_routes")
        old_routes = (
            [
                str(t).strip()
                for t in raw_old_routes
                if isinstance(t, str) and str(t).strip()
            ]
            if isinstance(raw_old_routes, list)
            else []
        )
        new_enabled = old_enabled if notify_enabled is None else bool(notify_enabled)
        new_routes = old_routes if cleaned_routes is None else list(cleaned_routes)

        try:
            hist_cols, skipped = await company_auto_db.prepare_update_history_columns(
                locked_row,
                update_fields={
                    "notify_enabled": new_enabled,
                    "notify_routes": new_routes,
                },
                actor_user_id=actor_uid,
                action="update",
                expected_config_version=validated_ver,
                skip_if_unchanged=True,
                changed_at_iso=datetime.now(UTC).isoformat(),
                conn=db_conn,
            )
        except AutomationVersionConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        current_ver = int(locked_row.get("config_version") or 1)
        if skipped:
            return {
                "ok": True,
                "automation_id": agent_id,
                "dalton_notify_effective": new_enabled,
                "dalton_notify_route_targets": new_routes,
                "config_version": current_ver,
            }

        new_ver = int(hist_cols["config_version"])
        async with db_conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE automations
                SET notify_enabled = %s,
                    notify_routes = %s,
                    config_version = %s,
                    active_version = %s,
                    updated_by = %s,
                    audit_history = %s,
                    updated_at = NOW()
                WHERE automation_id = %s::uuid
                  AND config_version = %s
                """,
                (
                    new_enabled,
                    Jsonb(new_routes),
                    new_ver,
                    int(hist_cols["active_version"]),
                    actor_uid,
                    Jsonb(hist_cols["audit_history"]),
                    agent_id,
                    current_ver,
                ),
            )
            if cur.rowcount != 1:
                raise HTTPException(
                    status_code=409,
                    detail=f"config_version conflict: expected {current_ver}",
                )
    return {
        "ok": True,
        "automation_id": agent_id,
        "dalton_notify_effective": new_enabled,
        "dalton_notify_route_targets": new_routes,
        "config_version": new_ver,
    }
