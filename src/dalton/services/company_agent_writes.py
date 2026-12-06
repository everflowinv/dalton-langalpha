"""Company-owned agent automation services (web member writes and admin CoS lifecycle).

Every row uses ``scope='company'``, ``user_id=COMPANY_SYSTEM_USER_ID``, and
``notify_storage_mode='task_row'``, while recording the real human caller in
``created_by`` / ``updated_by`` / ``deleted_by`` and ``audit_history``.

- Existing web-side helpers (``update_company_agent``, ``pause_company_agent``,
  ``resume_company_agent``) preserve internal-member and admin editing without
  creating tasks or mutating notification columns.
- Admin-only Chief of Staff helpers (``*_for_admin``) own their outer DB
  transaction, enforce verified auth modes, re-verify organization standing
  before locking, lock ``dalton_user_roles FOR SHARE`` inside the transaction,
  and support creation, merged updates (including task-row notifications),
  pause, resume, and same-connection soft delete.
- Read-only Chief of Staff helpers (``list_company_agents_for_cos``,
  ``get_company_agent_for_cos``) serve internal members and admins with
  agent-only pagination.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NoReturn
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from pydantic import ValidationError

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.company_identity import (
    COMPANY_SYSTEM_USER_ID,
    ensure_company_system_identity,
    is_company_system_user,
)
from src.dalton.database import company_automations as company_auto_db
from src.dalton.database import company_data_tasks as company_data_db
from src.dalton.services.company_automations import (
    AutomationVersionConflictError,
    apply_company_notify_representation,
    automation_history_context,
    require_company_scope_read_access,
    validate_expected_config_version,
)
from src.dalton.services.company_task_read import (
    is_shared_company_agent,
    scrub_company_agent_row,
)
from src.dalton.settings import get_dalton_auth_mode, get_dalton_settings
from src.server.database import automation as auto_db
from src.server.database.home_workspace import get_home_workspace_id
from src.server.database.pool import get_db_connection
from src.server.database.sql_fences import FENCE_LIVE_WORKSPACE
from src.server.database.user_lock import lock_user_writes
from src.server.database.workspace import (
    _USER_NAME_INDEX,
    _violated_index,
    create_workspace_on_computer,
)
from src.server.database.workspace_folders import folder_allocation
from src.server.database.workspace_names import (
    WorkspaceNameInvalid,
    WorkspaceNameTaken,
    checked_workspace_name,
    suffixed_name,
    workspace_name_key,
)
from src.server.dependencies.principal import Principal
from src.server.models.automation import (
    AutomationResponse,
    AutomationUpdate,
    _ScheduleFields,
    future_run,
    region_zone,
    run_time,
    zone_or_none,
)
from src.server.services import account as account_service
from src.server.services import membership as membership_service
from src.server.services.automation_scheduler import AutomationScheduler
from src.server.services.automations import lifecycle
from src.server.services.workspace_manager import WorkspaceManager
from src.server.utils.api import raise_not_found
from src.server.utils.db import UpdateQueryBuilder

# Stages stored on ``metadata.company_migration.stage``. The names are the
# ``dalton_company_migration_batches.stage`` check values. ``running``,
# ``done``, and ``rolled_back`` do not block a write.
_MIGRATION_FREEZE_STAGES = frozenset({"frozen", "rollback_frozen", "switching"})

_PROTECTED_WRITE_KEYS = (
    "scope",
    "user_id",
    "created_by",
    "updated_by",
    "audit_history",
    "config_version",
    "active_version",
    "notify_storage_mode",
    "notify_enabled",
    "notify_routes",
    "delivery_config",
    "deleted_at",
    "deleted_by",
)

# Migration state and pre-migration identity backups stay under server control.
# Replacing ordinary metadata preserves these stored values under the row lock.
_PROTECTED_MIGRATION_METADATA_KEYS = frozenset(
    {
        "pre_company_migration",
        "company_migration",
        "company_migration_batches",
    }
)


def company_migration_stage(metadata: Any) -> str | None:
    """Return the stored ``company_migration.stage`` text, or None when absent."""
    if not isinstance(metadata, Mapping):
        return None
    block = metadata.get("company_migration")
    if not isinstance(block, Mapping):
        return None
    stage = block.get("stage")
    if stage is None:
        return None
    text = str(stage).strip()
    return text or None


def company_delivery_is_nonempty(raw: Any) -> bool:
    """True when a delivery body names a method or any key other than ``methods``.

    Omitted, null, ``{}``, and blank method strings are empty. A webhook or
    other extra key is not empty, even when ``DeliveryConfig`` would drop it.
    """
    if raw is None:
        return False
    if not isinstance(raw, Mapping):
        return True
    methods = raw.get("methods")
    if isinstance(methods, str):
        if methods.strip():
            return True
    elif isinstance(methods, Sequence) and not isinstance(methods, (str, bytes)):
        if any(str(item).strip() for item in methods):
            return True
    elif methods:
        return True
    return any(key != "methods" for key in raw)


def assert_locked_company_agent(locked_row: Mapping[str, Any]) -> None:
    """Re-check company identity, deletion, notify mode, and migration freeze.

    Call this on the row locked in the write transaction, before history is
    prepared. Raises ``HTTPException`` so that transaction rolls back.
    """
    if locked_row.get("deleted_at") is not None:
        raise_not_found("Automation")
    user_id = str(locked_row.get("user_id") or "")
    scope = str(locked_row.get("scope") or "").strip()
    if scope != "company" or not is_company_system_user(user_id):
        raise HTTPException(status_code=409, detail="Company automation identity changed")
    mode = str(locked_row.get("notify_storage_mode") or "").strip()
    if mode != "task_row":
        raise HTTPException(
            status_code=409,
            detail="Company automations require notify_storage_mode='task_row'",
        )
    if company_migration_stage(locked_row.get("metadata")) in _MIGRATION_FREEZE_STAGES:
        raise HTTPException(status_code=409, detail="Company automation is migration-frozen")


def company_agent_write_response(row: Mapping[str, Any]) -> AutomationResponse:
    """Company read shape: scrub secrets and represent task-row notify."""
    response = AutomationResponse.model_validate(scrub_company_agent_row(row))
    apply_company_notify_representation(response, row)
    return response


def _require_company_version(raw_value: Any) -> int:
    """Company writes require a positive integer ``expected_config_version``."""
    validated = validate_expected_config_version(raw_value, provided=True)
    if validated is None:
        raise HTTPException(
            status_code=400,
            detail="expected_config_version must be a positive integer",
        )
    return validated


def _strip_company_protected_kwargs(effective_kwargs: dict[str, Any]) -> None:
    for key in _PROTECTED_WRITE_KEYS:
        effective_kwargs.pop(key, None)


def _plain_delivery(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return value


def _delivery_bodies(request: AutomationUpdate | None, fields: Mapping[str, Any]) -> list[Any]:
    """Delivery bodies taken from the actual ``delivery_config``.

    ``delivery_config_raw`` counts only when the model derived it from that
    same ``delivery_config`` (so keys ``DeliveryConfig`` drops are still
    visible). A caller-supplied raw without ``delivery_config`` is ignored.
    The parsed delivery is always checked too, so raw null or ``{}`` cannot
    hide methods.
    """
    bodies: list[Any] = []
    if request is not None and "delivery_config" in request.model_fields_set:
        if "delivery_config_raw" in request.model_fields_set:
            bodies.append(request.delivery_config_raw)
        bodies.append(_plain_delivery(request.delivery_config))
    if "delivery_config" in fields:
        bodies.append(fields.get("delivery_config"))
    return bodies


def _refuse_company_delivery(request: AutomationUpdate | None, fields: Mapping[str, Any]) -> None:
    if any(company_delivery_is_nonempty(body) for body in _delivery_bodies(request, fields)):
        raise HTTPException(
            status_code=400,
            detail="Company automations cannot set a non-empty delivery_config",
        )


def _migration_metadata_name(key: Any) -> str | None:
    text = str(key).strip().lower()
    if text in _PROTECTED_MIGRATION_METADATA_KEYS:
        return text
    return None


def _contains_protected_migration_metadata(value: Any) -> bool:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if _migration_metadata_name(key) is not None:
                return True
            if _contains_protected_migration_metadata(child):
                return True
        return False
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return any(_contains_protected_migration_metadata(item) for item in value)
    return False


def _submitted_metadata(
    request: AutomationUpdate | None, fields: Mapping[str, Any]
) -> list[Any]:
    payloads: list[Any] = []
    if request is not None and "metadata" in request.model_fields_set:
        payloads.append(request.metadata)
    if "metadata" in fields:
        payloads.append(fields.get("metadata"))
    return payloads


def _refuse_protected_migration_metadata(
    request: AutomationUpdate | None, fields: Mapping[str, Any]
) -> None:
    """Reject client writes of migration state or the pre-migration backup."""
    if any(
        _contains_protected_migration_metadata(payload)
        for payload in _submitted_metadata(request, fields)
    ):
        raise HTTPException(
            status_code=400,
            detail="Company automation metadata cannot set migration or backup fields",
        )


def _retain_protected_migration_metadata(
    locked_row: Mapping[str, Any], effective_kwargs: dict[str, Any]
) -> None:
    """Keep stored migration and backup metadata when ordinary metadata is replaced."""
    if "metadata" not in effective_kwargs:
        return
    incoming = effective_kwargs.get("metadata")
    if not isinstance(incoming, Mapping):
        return
    if _contains_protected_migration_metadata(incoming):
        raise HTTPException(
            status_code=400,
            detail="Company automation metadata cannot set migration or backup fields",
        )
    merged = dict(incoming)
    stored = locked_row.get("metadata")
    if isinstance(stored, Mapping):
        for key, value in stored.items():
            if _migration_metadata_name(key) is not None:
                merged[key] = value
    effective_kwargs["metadata"] = merged


async def _reconcile_watchlist_owner_metadata(
    principal: Principal,
    locked_row: Mapping[str, Any],
    effective_kwargs: dict[str, Any],
    locked_conn: Any,
) -> None:
    """Enforce admin-only binding of ``metadata.watchlist_owner_user_id`` to active internal/admin users."""
    if "metadata" not in effective_kwargs:
        return
    incoming = effective_kwargs.get("metadata")
    if not isinstance(incoming, Mapping):
        return
    from src.dalton.access_tiers import is_admin_user
    from src.dalton.watchlist.task_owner import (
        WATCHLIST_OWNER_METADATA_KEY,
        extract_watchlist_owner_user_id,
        validate_watchlist_owner_candidate,
    )

    stored_owner = extract_watchlist_owner_user_id(locked_row.get("metadata"))
    merged = dict(incoming)
    if WATCHLIST_OWNER_METADATA_KEY not in merged:
        if stored_owner is not None:
            merged[WATCHLIST_OWNER_METADATA_KEY] = stored_owner
            effective_kwargs["metadata"] = merged
        return

    new_owner = extract_watchlist_owner_user_id(merged)
    if new_owner is None:
        merged.pop(WATCHLIST_OWNER_METADATA_KEY, None)
    else:
        merged[WATCHLIST_OWNER_METADATA_KEY] = new_owner
    effective_kwargs["metadata"] = merged

    if new_owner == stored_owner:
        return

    if not await is_admin_user(principal.user_id, conn=locked_conn):
        raise HTTPException(
            status_code=403,
            detail="Only administrators can bind or change watchlist_owner_user_id",
        )
    if new_owner is not None:
        resolution = await validate_watchlist_owner_candidate(new_owner, conn=locked_conn)
        if not resolution.is_valid:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"watchlist_owner_user_id must be an active internal or admin member "
                    f"({resolution.reason or resolution.status})"
                ),
            )


async def _company_write_allowed(principal: Principal, automation_id: str) -> bool:
    """True when ``automation_id`` is a live shared company agent this caller may write.

    Returns False when the id is not a shared company agent, so the route can
    answer 404 without treating a private or research row as company-owned.
    """
    identity = await company_data_db.get_automation_owner_identity(automation_id)
    if not is_shared_company_agent(identity):
        return False
    await require_company_scope_read_access(principal)
    if is_company_system_user(principal.user_id):
        raise HTTPException(status_code=403, detail="Forbidden")
    if identity is not None and identity.get("deleted_at") is not None:
        raise_not_found("Automation")
    return True


async def _model_pref_for_lock(*, force: bool = False) -> dict[str, Any] | None:
    """Load the company user's model preference before the row lock, when needed."""
    from src.server.services.claude_code.hosted import checks_automations

    if not force and not checks_automations():
        return None
    from src.server.services.llm import user_models

    return await user_models.get_model_preference(COMPANY_SYSTEM_USER_ID)


async def update_company_agent(
    principal: Principal,
    automation_id: str,
    fields: dict[str, Any],
    *,
    request: AutomationUpdate | None = None,
    expected_config_version: int | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Update one existing company agent.

    Returns None when the id is not a shared company agent. The caller must
    already be an internal member or admin without ``computer_id``. The stored
    company notify columns are left unchanged.
    """
    if not await _company_write_allowed(principal, automation_id):
        return None
    version = _require_company_version(expected_config_version)
    _refuse_company_delivery(request, fields)
    _refuse_protected_migration_metadata(request, fields)
    writable = {
        key: value
        for key, value in fields.items()
        if key not in _PROTECTED_WRITE_KEYS
        and key not in {"expected_config_version", "delivery_config_raw"}
    }
    try:
        prepared = await lifecycle.prepare_owned_automation_update(
            automation_id,
            COMPANY_SYSTEM_USER_ID,
            writable,
            conn=conn,
            model_pref=None,
            delivery_checked=False,
        )
    except lifecycle.AutomationRefusal as exc:
        if exc.field == "reasoning_effort":
            raise HTTPException(status_code=422, detail=str(exc)) from None
        raise
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_url=False, include_context=False, include_input=False),
        ) from None
    if prepared is None:
        return None

    needs_effort_pref = (
        "llm_model" in prepared.update.model_fields_set
        or "reasoning_effort" in prepared.update.model_fields_set
        or prepared.current.get("reasoning_effort") is not None
    )
    pref_for_lock = await _model_pref_for_lock(force=needs_effort_pref)

    async def _reconcile(
        locked_row: Mapping[str, Any],
        effective_kwargs: dict[str, Any],
        locked_conn: Any,
    ) -> None:
        assert_locked_company_agent(locked_row)
        _strip_company_protected_kwargs(effective_kwargs)
        _retain_protected_migration_metadata(locked_row, effective_kwargs)
        await _reconcile_watchlist_owner_metadata(
            principal, locked_row, effective_kwargs, locked_conn
        )
        if not prepared.update_kwargs:
            return
        from src.dalton.services.team_model_catalog.service import (
            assert_model_not_retired_under_lock,
        )

        effective_model = effective_kwargs.get("llm_model", locked_row.get("llm_model"))
        if effective_model and "llm_model" in prepared.update.model_fields_set:
            await assert_model_not_retired_under_lock(
                locked_conn, str(effective_model), field="llm_model"
            )
        await lifecycle.recheck_locked_automation_update(
            user_id=COMPANY_SYSTEM_USER_ID,
            update=prepared.update,
            current=prepared.current,
            stored_in=prepared.stored_in,
            stored_pin=prepared.stored_pin,
            new_cron=prepared.new_cron,
            new_tz=prepared.new_tz,
            pref_for_lock=pref_for_lock,
            locked_row=locked_row,
            effective_kwargs=effective_kwargs,
            locked_conn=locked_conn,
        )

    updates_model = (
        "llm_model" in prepared.update.model_fields_set
        or "llm_model" in prepared.update_kwargs
    )
    record_history = bool(prepared.update_kwargs)
    from src.dalton.database.team_model_catalog import (
        acquire_catalog_shared_lock,
        is_conversation_db_pool_open,
    )
    from src.server.database.pool import get_db_connection

    async def _call_update(write_conn: Any) -> dict[str, Any] | None:
        with automation_history_context(
            actor_user_id=principal.user_id,
            action="update",
            expected_config_version=version,
            record_history=record_history,
            locked_row_reconciler=_reconcile,
            prelocked_pref_row={},
        ):
            if prepared.update_kwargs:
                return await auto_db.update_automation(
                    automation_id,
                    COMPANY_SYSTEM_USER_ID,
                    conn=write_conn,
                    **prepared.update_kwargs,
                )
            return await auto_db.update_automation(
                automation_id,
                COMPANY_SYSTEM_USER_ID,
                conn=write_conn,
            )

    try:
        if conn is not None:
            if updates_model or hasattr(conn, "execute"):
                await acquire_catalog_shared_lock(conn)
            return await _call_update(conn)
        if updates_model and is_conversation_db_pool_open():
            async with get_db_connection() as db_conn, db_conn.transaction():
                await acquire_catalog_shared_lock(db_conn)
                return await _call_update(db_conn)
        return await _call_update(None)
    except lifecycle.AutomationRefusal as exc:
        if exc.field == "reasoning_effort":
            raise HTTPException(status_code=422, detail=str(exc)) from None
        raise


async def pause_company_agent(
    principal: Principal,
    automation_id: str,
    *,
    expected_config_version: int | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Pause one existing company agent. Returns None when it is not company-owned."""
    if not await _company_write_allowed(principal, automation_id):
        return None
    version = _require_company_version(expected_config_version)
    current = await auto_db.get_automation(automation_id, COMPANY_SYSTEM_USER_ID, conn=conn)
    if current is None:
        return None
    update_kwargs = lifecycle.pause_update_fields(current)
    update_kwargs.pop("metadata", None)

    async def _reconcile(
        locked_row: Mapping[str, Any],
        effective_kwargs: dict[str, Any],
        _locked_conn: Any,
    ) -> None:
        assert_locked_company_agent(locked_row)
        _strip_company_protected_kwargs(effective_kwargs)
        lifecycle.apply_locked_pause_schedule(locked_row, effective_kwargs)

    with automation_history_context(
        actor_user_id=principal.user_id,
        action="pause",
        expected_config_version=version,
        locked_row_reconciler=_reconcile,
        prelocked_pref_row={},
    ):
        return await auto_db.update_automation(
            automation_id,
            COMPANY_SYSTEM_USER_ID,
            conn=conn,
            **update_kwargs,
        )


async def resume_company_agent(
    principal: Principal,
    automation_id: str,
    *,
    expected_config_version: int | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Resume one existing company agent. Returns None when it is not company-owned."""
    if not await _company_write_allowed(principal, automation_id):
        return None
    version = _require_company_version(expected_config_version)
    current = await auto_db.get_automation(automation_id, COMPANY_SYSTEM_USER_ID, conn=conn)
    if current is None:
        return None
    update_kwargs = lifecycle.resume_update_fields(current)

    async def _reconcile(
        locked_row: Mapping[str, Any],
        effective_kwargs: dict[str, Any],
        _locked_conn: Any,
    ) -> None:
        assert_locked_company_agent(locked_row)
        _strip_company_protected_kwargs(effective_kwargs)
        lifecycle.apply_locked_resume_schedule(locked_row, effective_kwargs)

    with automation_history_context(
        actor_user_id=principal.user_id,
        action="resume",
        expected_config_version=version,
        locked_row_reconciler=_reconcile,
        prelocked_pref_row={},
    ):
        return await auto_db.update_automation(
            automation_id,
            COMPANY_SYSTEM_USER_ID,
            conn=conn,
            **update_kwargs,
        )


# =============================================================================
# Admin-only Chief of Staff service layer (Lane 249 Step 1)
# =============================================================================

_UNSET: Any = object()
_CLEAR_TOKENS = frozenset({"", "default", "clear"})
_WORKSPACE_NAME_BASE_MAX_CHARS = 72
_WORKSPACE_NAME_RETRY_ATTEMPTS = 20
_MAX_COMPANY_NOTIFY_ROUTES = 20
_VALID_COS_LIST_STATUSES = frozenset({"active", "paused", "disabled", "attention"})
_VALID_CREATE_TRIGGER_TYPES = frozenset({"cron", "once"})


def _raise_coded_error(status_code: int, code: str, message: str) -> NoReturn:
    raise HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
    )


def _assert_write_auth_mode_supported() -> None:
    if get_dalton_auth_mode() == "oss":
        _raise_coded_error(
            403,
            "oss_auth_mode_unsupported",
            "无密码 OSS 模式不支持通过研究总监创建或修改公司公共任务",
        )


def _require_human_actor(
    actor_user_id: str | None,
    *,
    code: str = "forbidden_admin_only",
    message: str = "仅管理员可创建或修改公司公共任务",
) -> str:
    uid = str(actor_user_id or "").strip()
    if not uid or is_company_system_user(uid):
        _raise_coded_error(403, code, message)
    return uid


def _parse_company_agent_uuid(automation_id: str | None) -> str:
    raw = str(automation_id or "").strip()
    if raw.lower().startswith("data:"):
        _raise_coded_error(
            422,
            "use_dalton_system_jobs",
            "清单数据脚本任务（data:*）请改用 dalton_system_jobs 工具查看或管理",
        )
    try:
        return str(UUID(raw))
    except (ValueError, TypeError, AttributeError):
        _raise_coded_error(
            422,
            "invalid_automation_id",
            f"Invalid company automation UUID: {automation_id!r}",
        )


async def _assert_admin_tier_preflight(actor_user_id: str) -> None:
    """Fast pre-transaction admin check so non-admins cannot trigger company identity
    seeding or primary computer allocation before the write transaction locks."""
    from src.dalton.auth.roles import get_user_role

    # Read the role row itself, not the 5-second tier cache, so a just-demoted
    # admin cannot seed the company computer before the in-transaction recheck.
    async with get_db_connection() as conn:
        tier = await get_user_role(actor_user_id, conn=conn)
    if tier != "admin":
        _raise_coded_error(
            403,
            "forbidden_admin_only",
            "仅管理员可创建或修改公司公共任务",
        )


async def verify_admin_account_standing(actor_user_id: str) -> None:
    """Re-verify the admin's organization standing live before taking DB locks.

    Skips external calls when ``teams_door_open()`` is False (e.g. local deployments).
    Under ``recheck=True, answered_only=True``, stale ``last_known`` records during
    an auth outage or failure pause are rejected fail-closed.
    """
    if not membership_service.teams_door_open():
        return
    standing = await account_service.read_standing(
        actor_user_id,
        recheck=True,
        answered_only=True,
    )
    if standing.suspended:
        _raise_coded_error(
            403,
            "forbidden_account_suspended",
            "当前账号已被组织停用，无法修改公司公共任务",
        )
    if standing.account is None:
        _raise_coded_error(
            503,
            "account_standing_unavailable",
            "账号状态暂时无法核验，请稍后重试",
        )


async def _lock_and_assert_admin_role(cur: Any, actor_user_id: str) -> None:
    """Lock ``dalton_user_roles`` ``FOR SHARE`` in the write transaction and require ``admin``."""
    uid = str(actor_user_id or "").strip()
    if not uid or is_company_system_user(uid):
        _raise_coded_error(
            403,
            "forbidden_admin_revoked",
            "当前操作者不具备管理员权限，操作已取消",
        )
    await cur.execute(
        "SELECT tier FROM dalton_user_roles WHERE user_id = %s FOR SHARE",
        (uid,),
    )
    row = await cur.fetchone()
    raw_tier = (
        row["tier"]
        if isinstance(row, Mapping)
        else (row[0] if isinstance(row, (tuple, list)) and row else None)
    )
    tier = str(raw_tier or "").strip().lower()
    if tier != "admin":
        _raise_coded_error(
            403,
            "forbidden_admin_revoked",
            "当前操作者已不再具备管理员权限，操作已取消",
        )


def normalize_company_notify_routes(
    notify_routes: Sequence[str] | None,
) -> list[str]:
    """Validate, deduplicate, and capability-gate company task-row ``notify_routes``."""
    if notify_routes is None:
        return []
    if isinstance(notify_routes, (str, bytes)):
        _raise_coded_error(400, "invalid_notify_routes", "推送目标必须为字符串列表")

    from src.dalton.llm.model_prefs import is_valid_dalton_notify_target

    seen: set[str] = set()
    cleaned: list[str] = []
    for raw_t in notify_routes:
        if not isinstance(raw_t, str):
            _raise_coded_error(400, "invalid_notify_routes", "推送目标格式无效")
        tgt = raw_t.strip()
        if not tgt:
            continue
        if not is_valid_dalton_notify_target(tgt):
            _raise_coded_error(
                400,
                "invalid_notify_target",
                f"不支持的推送目标格式：{tgt}",
            )
        if tgt not in seen:
            seen.add(tgt)
            cleaned.append(tgt)
    if len(cleaned) > _MAX_COMPANY_NOTIFY_ROUTES:
        _raise_coded_error(
            400,
            "too_many_notify_routes",
            f"单个任务最多配置 {_MAX_COMPANY_NOTIFY_ROUTES} 个推送目标",
        )
    if cleaned and not has_capability(CapabilityId.CHANNEL_GATEWAY):
        _raise_coded_error(
            400,
            "channel_gateway_unavailable",
            "当前部署未启用渠道网关能力，无法配置非空推送目标",
        )
    return cleaned


def derive_company_workspace_base_name(task_name: str) -> str:
    """Derive a valid <=72-char and <=255-byte workspace base name from a company task name."""
    raw = " ".join(str(task_name or "").strip().split())
    candidate = suffixed_name(raw[:_WORKSPACE_NAME_BASE_MAX_CHARS].strip(), "")
    if not candidate:
        return "Company Task"
    try:
        return checked_workspace_name(candidate)
    except WorkspaceNameInvalid as exc:
        if exc.reason == "reserved":
            prefixed = suffixed_name(
                f"Task {candidate}"[:_WORKSPACE_NAME_BASE_MAX_CHARS].strip(), ""
            )
            try:
                return checked_workspace_name(prefixed)
            except WorkspaceNameInvalid:
                return "Company Task"
        return "Company Task"


def with_workspace_name_suffix(base_name: str, suffix_num: int) -> str:
    """Append ``-N`` via ``suffixed_name`` so char (<=80) and UTF-8 byte (<=255) caps keep the suffix."""
    base = derive_company_workspace_base_name(base_name)
    if suffix_num <= 1:
        return checked_workspace_name(base)
    suffix = f"-{suffix_num}"
    candidate = suffixed_name(base, suffix)
    try:
        return checked_workspace_name(candidate)
    except WorkspaceNameInvalid:
        return checked_workspace_name(suffixed_name("Company Task", suffix))


def pick_free_company_workspace_name(
    base_name: str,
    taken_keys: set[str],
    *,
    start_index: int = 1,
) -> tuple[str, int]:
    """Pick the first workspace name (base, ``-2``, ``-3``, ...) not in ``taken_keys``."""
    idx = max(1, start_index)
    while True:
        cand = with_workspace_name_suffix(base_name, idx)
        if workspace_name_key(cand) not in taken_keys:
            return cand, idx
        idx += 1


async def _fetch_live_workspace_name_keys_in_tx(
    user_id: str,
    *,
    conn: Any,
) -> set[str]:
    """Query live workspace ``name_key`` holders strictly on ``conn`` (never borrows a pool conn)."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"""
            SELECT name_key FROM workspaces
            WHERE user_id = %s AND name_key IS NOT NULL
              AND {FENCE_LIVE_WORKSPACE}
            """,
            (user_id,),
        )
        rows = await cur.fetchall()
    keys: set[str] = set()
    for row in rows:
        val = row["name_key"] if isinstance(row, Mapping) else row[0]
        if val:
            keys.add(str(val))
    return keys


async def plan_company_workspace_name(
    task_name: str,
    *,
    conn: Any = None,
) -> str:
    """Compute a preview ``planned_workspace_name`` (<=80 chars) deduplicated against company workspaces."""
    base = derive_company_workspace_base_name(task_name)
    async with get_db_connection(conn) as db_conn:
        taken = await _fetch_live_workspace_name_keys_in_tx(
            COMPANY_SYSTEM_USER_ID, conn=db_conn
        )
    planned, _ = pick_free_company_workspace_name(base, taken, start_index=1)
    return planned


def _parse_and_validate_timezone(raw_tz: str | None, *, default_tz: str) -> str:
    tz = (str(raw_tz).strip() if raw_tz is not None else "") or default_tz
    try:
        region_zone(tz)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if zone_or_none(tz) is None:
        raise HTTPException(status_code=422, detail=f"unknown IANA timezone {tz!r}")
    return tz


def _validate_cron_expression(raw_cron: str | None) -> str:
    cleaned = str(raw_cron or "").strip()
    if not cleaned:
        raise HTTPException(
            status_code=422,
            detail="cron_expression is required for a 'cron' automation",
        )
    try:
        _ScheduleFields._cron_parses(cleaned)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return cleaned


def _parse_once_run_at(
    raw_value: datetime | str,
    tz_name: str,
    *,
    require_future: bool = True,
) -> datetime:
    """Parse ``next_run_at`` for a ``once`` automation, attaching ``tz_name`` when naive."""
    if isinstance(raw_value, str):
        try:
            when = run_time(raw_value)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    elif isinstance(raw_value, datetime):
        when = raw_value
    else:
        raise HTTPException(
            status_code=422,
            detail="next_run_at must be an ISO 8601 datetime string or datetime",
        )
    if when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo(tz_name))
    if require_future:
        try:
            future_run(when, tz_name)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    return when.astimezone(UTC)


def _assert_once_still_future(when: datetime, tz_name: str) -> None:
    try:
        future_run(when, tz_name)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


def _normalize_optional_model(raw_model: str | None) -> str | None:
    if raw_model is None:
        return None
    cleaned = str(raw_model).strip()
    if cleaned.lower() in _CLEAR_TOKENS:
        return None
    return cleaned


def _normalize_optional_effort(raw_effort: str | None) -> str | None:
    if raw_effort is None:
        return None
    cleaned = str(raw_effort).strip().lower()
    if cleaned in _CLEAR_TOKENS:
        return None
    from src.llms.reasoning import REASONING_LEVELS

    if cleaned not in REASONING_LEVELS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"invalid reasoning_effort {raw_effort!r}; "
                f"expected one of: {', '.join(REASONING_LEVELS)}"
            ),
        )
    return cleaned


async def _validate_company_model_under_lock(
    db_conn: Any,
    model_name: str,
) -> tuple[str, dict[str, Any]]:
    """Verify ``model_name`` is an active system/team catalog model (never personal BYOK)."""
    from src.dalton.services.team_model_catalog.service import (
        assert_model_not_retired_under_lock,
    )
    from src.server.services.llm import user_models

    compiled = await assert_model_not_retired_under_lock(
        db_conn,
        model_name,
        field="llm_model",
        allow_custom=False,
    )
    if compiled is not None:
        entry = compiled.model_config.get_model_config(model_name)
        if isinstance(entry, Mapping):
            return user_models.ModelSource.SYSTEM, dict(entry)
    source, entry = await user_models.classify_model(
        COMPANY_SYSTEM_USER_ID,
        model_name,
        _pref_cache={},
        ignore_custom_models=True,
    )
    if source != user_models.ModelSource.SYSTEM:
        _raise_coded_error(
            400,
            "model_unavailable",
            f"Model '{model_name}' is not available in the system or team catalog.",
        )
    return source, dict(entry) if isinstance(entry, Mapping) else {}


async def _fetch_company_agent_by_id_in_tx(
    automation_id: str,
    *,
    conn: Any,
) -> dict[str, Any] | None:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"""
            SELECT {auto_db.AUTOMATION_COLUMNS}
            FROM automations
            WHERE automation_id = %s::uuid
            """,
            (automation_id,),
        )
        row = await cur.fetchone()
    return dict(row) if row else None


def _is_idempotent_company_replay(
    row: Mapping[str, Any],
    actor_user_id: str,
) -> bool:
    return (
        str(row.get("scope") or "").strip() == "company"
        and str(row.get("user_id") or "").strip() == COMPANY_SYSTEM_USER_ID
        and str(row.get("created_by") or "").strip() == actor_user_id
    )


async def create_company_agent_for_admin(
    actor_user_id: str,
    *,
    name: str,
    instruction: str,
    trigger_type: str = "cron",
    cron_expression: str | None = None,
    next_run_at: datetime | str | None = None,
    timezone: str | None = None,
    description: str | None = None,
    llm_model: str | None = None,
    reasoning_effort: str | None = None,
    notify_enabled: bool = True,
    notify_routes: Sequence[str] | None = None,
    watchlist_owner_user_id: str | None = None,
    workspace_id: str | None = None,
    planned_automation_id: str | None = None,
    planned_workspace_name: str | None = None,
    planned_workspace_id: str | None = None,
) -> dict[str, Any]:
    """Create a company-owned agent automation for a verified admin.

    Owns its outer database transaction so ``resolve_binding`` always runs
    after the workspace and automation rows have committed. Lock order matches
    ``AutomationFile`` on ``COMPANY_SYSTEM_USER_ID``:
    ``acquire_catalog_shared_lock`` (when ``llm_model`` is set) ->
    ``dalton_user_roles FOR SHARE`` -> ``lock_user_automations`` ->
    ``folder_allocation`` + ``lock_user_writes`` (via ``create_workspace_on_computer``).
    """
    from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock
    from src.dalton.watchlist.task_owner import (
        WATCHLIST_OWNER_METADATA_KEY,
        validate_watchlist_owner_candidate,
    )

    _assert_write_auth_mode_supported()
    actor_uid = _require_human_actor(actor_user_id)

    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 255:
        raise HTTPException(
            status_code=422,
            detail="name must be between 1 and 255 characters",
        )
    clean_instruction = str(instruction or "").strip()
    if not clean_instruction:
        raise HTTPException(status_code=422, detail="instruction must be non-empty")
    clean_description = (
        str(description).strip() if isinstance(description, str) else None
    ) or None

    clean_trigger = str(trigger_type or "cron").strip().lower()
    if clean_trigger not in _VALID_CREATE_TRIGGER_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported trigger_type {trigger_type!r}; expected 'cron' or 'once'",
        )

    default_tz = (
        str(getattr(get_dalton_settings().autonomy, "timezone", "") or "").strip()
        or "Asia/Shanghai"
    )
    tz = _parse_and_validate_timezone(timezone, default_tz=default_tz)

    clean_cron: str | None = None
    resolved_next_run: datetime | None = None
    if clean_trigger == "cron":
        if next_run_at is not None:
            raise HTTPException(
                status_code=422,
                detail="next_run_at does not apply to a 'cron' automation",
            )
        clean_cron = _validate_cron_expression(cron_expression)
        resolved_next_run = AutomationScheduler.calculate_first_run(clean_cron, tz)
    else:
        if cron_expression is not None:
            raise HTTPException(
                status_code=422,
                detail="cron_expression does not apply to a 'once' automation",
            )
        if next_run_at is None:
            raise HTTPException(
                status_code=422,
                detail="next_run_at is required for a 'once' automation",
            )
        # Allow parsing without failing yet if this is an idempotent replay of an
        # already-committed planned_automation_id; non-replays verify future_run below.
        resolved_next_run = _parse_once_run_at(
            next_run_at,
            tz,
            require_future=planned_automation_id is None,
        )

    clean_model = _normalize_optional_model(llm_model)
    effort_set = reasoning_effort is not None
    clean_effort = _normalize_optional_effort(reasoning_effort)
    clean_routes = normalize_company_notify_routes(notify_routes)
    clean_watchlist_owner = (
        str(watchlist_owner_user_id).strip()
        if watchlist_owner_user_id is not None
        else ""
    ) or None

    if planned_automation_id is not None:
        automation_id = _parse_company_agent_uuid(planned_automation_id)
    else:
        automation_id = str(uuid4())

    explicit_ws_id: str | None = None
    if workspace_id is not None:
        try:
            explicit_ws_id = str(UUID(str(workspace_id).strip()))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(
                status_code=422,
                detail=f"Invalid workspace_id: {workspace_id!r}",
            ) from None

    ws_base_name: str | None = None
    if explicit_ws_id is None:
        if planned_workspace_name is not None and str(planned_workspace_name).strip():
            raw_planned_ws = str(planned_workspace_name).strip()
            try:
                ws_base_name = checked_workspace_name(raw_planned_ws)
            except WorkspaceNameInvalid:
                ws_base_name = derive_company_workspace_base_name(raw_planned_ws)
        else:
            ws_base_name = derive_company_workspace_base_name(clean_name)

    # Fast pre-transaction admin check BEFORE company identity seeding or primary
    # computer allocation; the write transaction still re-verifies FOR SHARE.
    await _assert_admin_tier_preflight(actor_uid)

    # Pre-lock standing check (never holds a DB lock across network I/O).
    await verify_admin_account_standing(actor_uid)

    # Fast-path idempotent replay check for stable planned_automation_id before
    # calling ensure_primary_computer or failing future_run on an already-created row.
    if planned_automation_id is not None:
        async with get_db_connection() as probe_conn, probe_conn.transaction():
            existing_probe = await _fetch_company_agent_by_id_in_tx(
                automation_id, conn=probe_conn
            )
            if existing_probe is not None:
                async with probe_conn.cursor(row_factory=dict_row) as probe_cur:
                    await _lock_and_assert_admin_role(probe_cur, actor_uid)
                if _is_idempotent_company_replay(existing_probe, actor_uid):
                    return existing_probe
                raise HTTPException(
                    status_code=409,
                    detail="Automation ID already exists",
                )

    if clean_trigger == "once" and resolved_next_run is not None and planned_automation_id is not None:
        _assert_once_still_future(resolved_next_run, tz)

    # Ensure company system identity and primary computer outside write advisory locks.
    await ensure_company_system_identity()
    computer_id: str | None = None
    if explicit_ws_id is None:
        assert ws_base_name is not None
        primary_computer = await WorkspaceManager.get_instance().ensure_primary_computer(
            COMPANY_SYSTEM_USER_ID,
            default_name=ws_base_name,
        )
        computer_id = str(primary_computer["computer_id"])

    created_row: dict[str, Any] | None = None
    created_ws: dict[str, Any] | None = None

    async with get_db_connection() as db_conn, db_conn.transaction():
        if clean_model is not None:
            await acquire_catalog_shared_lock(db_conn)
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await _lock_and_assert_admin_role(cur, actor_uid)
        await auto_db.lock_user_automations(COMPANY_SYSTEM_USER_ID, conn=db_conn)

        # In-transaction idempotent replay check under lock_user_automations.
        existing = await _fetch_company_agent_by_id_in_tx(automation_id, conn=db_conn)
        if existing is not None:
            if _is_idempotent_company_replay(existing, actor_uid):
                return existing
            raise HTTPException(
                status_code=409,
                detail="Automation ID already exists",
            )

        classified: tuple[str, dict[str, Any]] | None = None
        if clean_model is not None:
            classified = await _validate_company_model_under_lock(db_conn, clean_model)
        try:
            _, final_effort = await lifecycle._reconcile_reasoning_effort(
                COMPANY_SYSTEM_USER_ID,
                target_model=clean_model,
                effort_set=effort_set,
                raw_effort=clean_effort,
                stored_effort=None,
                is_create=True,
                model_pref={},
                classified=classified,
                model_changed=bool(clean_model),
            )
        except lifecycle.AutomationRefusal as exc:
            if exc.field == "reasoning_effort":
                _raise_coded_error(
                    422,
                    "reasoning_effort_unavailable",
                    str(exc),
                )
            raise HTTPException(status_code=422, detail=str(exc)) from None
        if final_effort != clean_effort:
            _raise_coded_error(
                422,
                "reasoning_effort_unavailable",
                (
                    f"reasoning_effort {clean_effort!r} normalized to {final_effort!r} "
                    f"under current catalog for model {clean_model!r}"
                ),
            )

        metadata: dict[str, Any] = {}
        if clean_watchlist_owner is not None:
            resolution = await validate_watchlist_owner_candidate(
                clean_watchlist_owner, conn=db_conn
            )
            if not resolution.is_valid:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"watchlist_owner_user_id must be an active internal or admin member "
                        f"({resolution.reason or resolution.status})"
                    ),
                )
            metadata[WATCHLIST_OWNER_METADATA_KEY] = clean_watchlist_owner

        if explicit_ws_id is not None:
            company_home_id = get_home_workspace_id(COMPANY_SYSTEM_USER_ID)
            if explicit_ws_id == company_home_id:
                raise HTTPException(
                    status_code=422,
                    detail="Company automations must run in a dedicated company workspace, not Home",
                )
            async with db_conn.cursor(row_factory=dict_row) as ws_cur:
                await ws_cur.execute(
                    """
                    SELECT workspace_id, user_id, name, status, config
                    FROM workspaces
                    WHERE workspace_id = %s::uuid
                    FOR SHARE
                    """,
                    (explicit_ws_id,),
                )
                ws_row = await ws_cur.fetchone()
            if ws_row is None or str(ws_row.get("status") or "") == "deleted":
                raise_not_found("Workspace")
            if str(ws_row.get("user_id") or "") != COMPANY_SYSTEM_USER_ID:
                raise HTTPException(
                    status_code=403,
                    detail="Workspace does not belong to the company identity",
                )
            from src.server.database.home_workspace import is_reserved_row

            # The scheduler routes any row it reads as Home to Home, so use its test.
            if is_reserved_row(ws_row):
                raise HTTPException(
                    status_code=422,
                    detail="Company automations must run in a dedicated company workspace, not Home",
                )
            # Re-verify once schedule is still in the future after all locks, right before insert.
            if clean_trigger == "once" and resolved_next_run is not None:
                _assert_once_still_future(resolved_next_run, tz)
            created_row = await company_auto_db.insert_company_agent_automation_in_tx(
                db_conn,
                automation_id=automation_id,
                actor_user_id=actor_uid,
                name=clean_name,
                trigger_type=clean_trigger,
                instruction=clean_instruction,
                workspace_id=explicit_ws_id,
                description=clean_description,
                cron_expression=clean_cron,
                timezone=tz,
                next_run_at=resolved_next_run,
                llm_model=clean_model,
                reasoning_effort=final_effort,
                notify_enabled=bool(notify_enabled),
                notify_routes=clean_routes,
                metadata=metadata,
            )
        else:
            assert computer_id is not None
            assert ws_base_name is not None
            async with folder_allocation(computer_id, conn=db_conn) as alloc_conn:
                async with alloc_conn.cursor(row_factory=dict_row) as lock_cur:
                    await lock_user_writes(lock_cur, COMPANY_SYSTEM_USER_ID)
                # Re-verify once schedule AFTER acquiring folder_allocation and lock_user_writes.
                if clean_trigger == "once" and resolved_next_run is not None:
                    _assert_once_still_future(resolved_next_run, tz)
                taken_keys = await _fetch_live_workspace_name_keys_in_tx(
                    COMPANY_SYSTEM_USER_ID, conn=alloc_conn
                )
                candidate_name, next_idx = pick_free_company_workspace_name(
                    ws_base_name, taken_keys, start_index=1
                )

                created_holder: dict[str, dict[str, Any]] = {}

                async def _insert_cb(cb_conn: Any, inserted_ws: Mapping[str, Any]) -> None:
                    if clean_trigger == "once" and resolved_next_run is not None:
                        _assert_once_still_future(resolved_next_run, tz)
                    created_holder["row"] = (
                        await company_auto_db.insert_company_agent_automation_in_tx(
                            cb_conn,
                            automation_id=automation_id,
                            actor_user_id=actor_uid,
                            name=clean_name,
                            trigger_type=clean_trigger,
                            instruction=clean_instruction,
                            workspace_id=str(inserted_ws["workspace_id"]),
                            description=clean_description,
                            cron_expression=clean_cron,
                            timezone=tz,
                            next_run_at=resolved_next_run,
                            llm_model=clean_model,
                            reasoning_effort=final_effort,
                            notify_enabled=bool(notify_enabled),
                            notify_routes=clean_routes,
                            metadata=metadata,
                        )
                    )

                for attempt in range(_WORKSPACE_NAME_RETRY_ATTEMPTS):
                    created_holder.clear()
                    try:
                        async with alloc_conn.transaction():
                            ws_row = await create_workspace_on_computer(
                                COMPANY_SYSTEM_USER_ID,
                                candidate_name,
                                computer_id,
                                workspace_id=planned_workspace_id if attempt == 0 else None,
                                on_workspace_inserted=_insert_cb,
                                conn=alloc_conn,
                            )
                    except (WorkspaceNameTaken, UniqueViolation) as exc:
                        if (
                            isinstance(exc, UniqueViolation)
                            and _violated_index(exc) != _USER_NAME_INDEX
                        ):
                            raise
                        # Savepoint rolled back cleanly; query holders on the SAME connection.
                        taken_keys = await _fetch_live_workspace_name_keys_in_tx(
                            COMPANY_SYSTEM_USER_ID, conn=alloc_conn
                        )
                        taken_keys.add(workspace_name_key(candidate_name))
                        candidate_name, next_idx = pick_free_company_workspace_name(
                            ws_base_name,
                            taken_keys,
                            start_index=max(2, next_idx + 1),
                        )
                        continue
                    if ws_row is None:
                        raise HTTPException(
                            status_code=503,
                            detail="Company primary computer is unavailable",
                        )
                    if "row" not in created_holder:
                        raise RuntimeError(
                            "Workspace insertion callback did not persist company automation"
                        )
                    created_ws = dict(ws_row)
                    created_row = created_holder["row"]
                    break
                else:
                    raise HTTPException(
                        status_code=409,
                        detail="Unable to allocate a unique company workspace name",
                    )

    if created_ws is not None:
        await WorkspaceManager.get_instance().resolve_binding(
            str(created_ws["workspace_id"]),
            workspace=created_ws,
        )
    assert created_row is not None
    return created_row


async def update_company_agent_for_admin(
    actor_user_id: str,
    automation_id: str,
    *,
    expected_config_version: int,
    name: str | Any = _UNSET,
    description: str | None | Any = _UNSET,
    instruction: str | Any = _UNSET,
    trigger_type: str | Any = _UNSET,
    cron_expression: str | None | Any = _UNSET,
    next_run_at: datetime | str | None | Any = _UNSET,
    timezone: str | Any = _UNSET,
    llm_model: str | None | Any = _UNSET,
    reasoning_effort: str | None | Any = _UNSET,
    notify_enabled: bool | None | Any = _UNSET,
    notify_routes: Sequence[str] | None | Any = _UNSET,
    watchlist_owner_user_id: str | None | Any = _UNSET,
) -> dict[str, Any]:
    """Update task fields and/or task-row notify settings in one version bump for a verified admin.

    Owns its outer database transaction.
    """
    from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock
    from src.dalton.watchlist.task_owner import (
        WATCHLIST_OWNER_METADATA_KEY,
        validate_watchlist_owner_candidate,
    )

    _assert_write_auth_mode_supported()
    actor_uid = _require_human_actor(actor_user_id)
    clean_id = _parse_company_agent_uuid(automation_id)
    version = _require_company_version(expected_config_version)

    has_any_field = any(
        val is not _UNSET
        for val in (
            name,
            description,
            instruction,
            trigger_type,
            cron_expression,
            next_run_at,
            timezone,
            llm_model,
            reasoning_effort,
            notify_enabled,
            notify_routes,
            watchlist_owner_user_id,
        )
    )
    if not has_any_field:
        raise HTTPException(
            status_code=400,
            detail="No fields provided for company automation update",
        )

    clean_name: str | None = None
    if name is not _UNSET:
        clean_name = str(name or "").strip()
        if not clean_name or len(clean_name) > 255:
            raise HTTPException(
                status_code=422,
                detail="name must be between 1 and 255 characters",
            )

    clean_description: str | None = None
    description_touched = description is not _UNSET
    if description_touched:
        clean_description = (
            str(description).strip() if isinstance(description, str) else None
        ) or None

    clean_instruction: str | None = None
    if instruction is not _UNSET:
        clean_instruction = str(instruction or "").strip()
        if not clean_instruction:
            raise HTTPException(status_code=422, detail="instruction must be non-empty")

    tz_touched = timezone is not _UNSET
    clean_tz: str | None = None
    if tz_touched:
        raw_tz = str(timezone or "").strip()
        if not raw_tz:
            raise HTTPException(status_code=422, detail="timezone must be non-empty")
        clean_tz = _parse_and_validate_timezone(raw_tz, default_tz=raw_tz)

    cron_touched = cron_expression is not _UNSET
    clean_cron: str | None = None
    if cron_touched and cron_expression is not None:
        clean_cron = _validate_cron_expression(cron_expression)

    once_touched = next_run_at is not _UNSET
    if once_touched and next_run_at is not None and isinstance(next_run_at, str):
        try:
            run_time(next_run_at)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    model_touched = llm_model is not _UNSET
    clean_model = _normalize_optional_model(llm_model) if model_touched else None

    effort_touched = reasoning_effort is not _UNSET
    clean_effort = (
        _normalize_optional_effort(reasoning_effort) if effort_touched else None
    )

    notify_enabled_touched = notify_enabled is not _UNSET
    if notify_enabled_touched and not isinstance(notify_enabled, bool):
        raise HTTPException(
            status_code=422,
            detail="notify_enabled must be a boolean",
        )

    notify_routes_touched = notify_routes is not _UNSET
    clean_routes = (
        normalize_company_notify_routes(notify_routes)
        if notify_routes_touched
        else None
    )

    watchlist_touched = watchlist_owner_user_id is not _UNSET
    clean_watchlist_owner: str | None = None
    if watchlist_touched:
        clean_watchlist_owner = (
            str(watchlist_owner_user_id).strip()
            if watchlist_owner_user_id is not None
            else ""
        ) or None

    # Pre-lock standing check (never holds a DB lock across network I/O).
    await verify_admin_account_standing(actor_uid)

    returning_cols = [
        c.strip() for c in auto_db.AUTOMATION_COLUMNS.strip().split(",") if c.strip()
    ]
    nullable_update_cols = frozenset(
        {
            "description",
            "llm_model",
            "reasoning_effort",
            "cron_expression",
            "next_run_at",
            "updated_by",
        }
    )

    async with get_db_connection() as db_conn, db_conn.transaction():
        if model_touched and clean_model is not None:
            await acquire_catalog_shared_lock(db_conn)
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await _lock_and_assert_admin_role(cur, actor_uid)
            await cur.execute(
                f"""
                SELECT {auto_db.AUTOMATION_COLUMNS}, audit_history
                FROM automations
                WHERE automation_id = %s::uuid
                FOR UPDATE
                """,
                (clean_id,),
            )
            locked_row = await cur.fetchone()
            if not locked_row:
                raise_not_found("Automation")
            assert_locked_company_agent(locked_row)

            stored_trigger = (
                str(locked_row.get("trigger_type") or "cron").strip().lower()
            )
            if trigger_type is not _UNSET and trigger_type is not None:
                req_trigger = str(trigger_type).strip().lower()
                if req_trigger != stored_trigger:
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"Cannot change trigger_type from '{stored_trigger}' to '{req_trigger}'; "
                            "create a new automation instead"
                        ),
                    )

            update_fields: dict[str, Any] = {}
            if clean_name is not None:
                update_fields["name"] = clean_name
            if description_touched:
                update_fields["description"] = clean_description
            if clean_instruction is not None:
                update_fields["instruction"] = clean_instruction
            if tz_touched and clean_tz is not None:
                update_fields["timezone"] = clean_tz

            eff_tz = (
                clean_tz
                if (tz_touched and clean_tz is not None)
                else str(locked_row.get("timezone") or "UTC")
            )

            if stored_trigger == "cron":
                if once_touched and next_run_at is not None:
                    raise HTTPException(
                        status_code=422,
                        detail="next_run_at does not apply to a 'cron' automation",
                    )
                if cron_touched:
                    if clean_cron is None:
                        raise HTTPException(
                            status_code=422,
                            detail="cron_expression cannot be cleared on a 'cron' automation",
                        )
                    update_fields["cron_expression"] = clean_cron
                if cron_touched or tz_touched:
                    eff_cron = (
                        clean_cron
                        if (cron_touched and clean_cron is not None)
                        else str(locked_row.get("cron_expression") or "").strip()
                    )
                    if not eff_cron:
                        raise HTTPException(
                            status_code=422,
                            detail="cron_expression is missing on this 'cron' automation",
                        )
                    if locked_row.get("status") == "active":
                        update_fields["next_run_at"] = (
                            AutomationScheduler.calculate_first_run(eff_cron, eff_tz)
                        )
            elif stored_trigger == "once":
                if cron_touched and cron_expression is not None:
                    raise HTTPException(
                        status_code=422,
                        detail="cron_expression does not apply to a 'once' automation",
                    )
                if once_touched:
                    if next_run_at is None:
                        raise HTTPException(
                            status_code=422,
                            detail="next_run_at cannot be cleared on a 'once' automation",
                        )
                    resolved_once = _parse_once_run_at(
                        next_run_at,
                        eff_tz,
                        require_future=True,
                    )
                    update_fields["next_run_at"] = resolved_once
                    once_iso = company_auto_db._to_iso_str(resolved_once)
                    if once_iso is not None:
                        merged_meta = dict(locked_row.get("metadata") or {})
                        merged_meta["once_schedule_at"] = once_iso
                        update_fields["metadata"] = merged_meta
            else:
                if (cron_touched and cron_expression is not None) or (
                    once_touched and next_run_at is not None
                ):
                    raise HTTPException(
                        status_code=422,
                        detail=f"Schedule fields do not apply to a '{stored_trigger}' automation",
                    )

            stored_model = locked_row.get("llm_model")
            stored_effort = locked_row.get("reasoning_effort")
            target_model = clean_model if model_touched else stored_model
            model_changed = model_touched and (clean_model != stored_model)
            classified: tuple[str, dict[str, Any]] | None = None
            if model_touched and clean_model is not None:
                classified = await _validate_company_model_under_lock(
                    db_conn, clean_model
                )
            if model_touched:
                update_fields["llm_model"] = clean_model
            if model_touched or effort_touched or stored_effort is not None:
                try:
                    should_write_effort, normalized_effort = (
                        await lifecycle._reconcile_reasoning_effort(
                            COMPANY_SYSTEM_USER_ID,
                            target_model=target_model,
                            effort_set=effort_touched,
                            raw_effort=clean_effort if effort_touched else None,
                            stored_effort=stored_effort,
                            is_create=False,
                            model_pref={},
                            classified=classified,
                            model_changed=model_changed,
                        )
                    )
                except lifecycle.AutomationRefusal as exc:
                    if exc.field == "reasoning_effort":
                        _raise_coded_error(
                            422,
                            "reasoning_effort_unavailable",
                            str(exc),
                        )
                    raise HTTPException(status_code=422, detail=str(exc)) from None
                if effort_touched and normalized_effort != clean_effort:
                    _raise_coded_error(
                        422,
                        "reasoning_effort_unavailable",
                        (
                            f"reasoning_effort {clean_effort!r} normalized to {normalized_effort!r} "
                            f"under current catalog for model {target_model!r}"
                        ),
                    )
                if should_write_effort:
                    update_fields["reasoning_effort"] = normalized_effort

            if watchlist_touched:
                merged_meta = dict(
                    update_fields.get("metadata")
                    if isinstance(update_fields.get("metadata"), Mapping)
                    else (locked_row.get("metadata") or {})
                )
                if clean_watchlist_owner is None:
                    merged_meta.pop(WATCHLIST_OWNER_METADATA_KEY, None)
                else:
                    resolution = await validate_watchlist_owner_candidate(
                        clean_watchlist_owner, conn=db_conn
                    )
                    if not resolution.is_valid:
                        raise HTTPException(
                            status_code=422,
                            detail=(
                                f"watchlist_owner_user_id must be an active internal or admin member "
                                f"({resolution.reason or resolution.status})"
                            ),
                        )
                    merged_meta[WATCHLIST_OWNER_METADATA_KEY] = clean_watchlist_owner
                update_fields["metadata"] = merged_meta

            if notify_enabled_touched:
                update_fields["notify_enabled"] = bool(notify_enabled)
            if notify_routes_touched and clean_routes is not None:
                update_fields["notify_routes"] = list(clean_routes)

            try:
                hist_cols, is_noop = (
                    await company_auto_db.prepare_update_history_columns(
                        locked_row,
                        update_fields,
                        actor_user_id=actor_uid,
                        action="update",
                        expected_config_version=version,
                        skip_if_unchanged=True,
                        pref_row={},
                        changed_at_iso=datetime.now(UTC).isoformat(),
                        conn=db_conn,
                    )
                )
            except AutomationVersionConflictError as exc:
                _raise_coded_error(409, "version_conflict", str(exc))

            if is_noop:
                return dict(locked_row)

            builder = UpdateQueryBuilder()
            for col in (
                "name",
                "description",
                "cron_expression",
                "timezone",
                "instruction",
                "llm_model",
                "reasoning_effort",
                "next_run_at",
                "notify_enabled",
            ):
                if col in update_fields:
                    builder.add_field(
                        col,
                        update_fields[col],
                        nullable=col in nullable_update_cols,
                    )
            for json_col in ("notify_routes", "metadata"):
                if json_col in update_fields and update_fields[json_col] is not None:
                    builder.add_field(json_col, update_fields[json_col], is_json=True)
            builder.add_field("config_version", hist_cols["config_version"])
            builder.add_field("active_version", hist_cols["active_version"])
            builder.add_field("updated_by", hist_cols["updated_by"], nullable=True)
            builder.add_field("audit_history", hist_cols["audit_history"], is_json=True)

            current_ver = int(locked_row.get("config_version") or 1)
            query, params = builder.build(
                table="automations",
                where_clause=(
                    "automation_id = %s::uuid AND user_id = %s "
                    "AND deleted_at IS NULL AND config_version = %s"
                ),
                where_params=[clean_id, COMPANY_SYSTEM_USER_ID, current_ver],
                returning_columns=returning_cols,
            )
            query = f"""
                WITH updated AS ({query})
                SELECT updated.*, le.last_execution
                FROM updated
                {auto_db._last_execution_join("updated")}
            """
            await cur.execute(query, params)
            updated = await cur.fetchone()
            if not updated:
                _raise_coded_error(
                    409,
                    "version_conflict",
                    f"Configuration version conflict: expected {current_ver}",
                )
            return dict(updated)


async def pause_company_agent_for_admin(
    actor_user_id: str,
    automation_id: str,
    *,
    expected_config_version: int,
) -> dict[str, Any]:
    """Pause one company agent for a verified admin under ``dalton_user_roles FOR SHARE``.

    Owns its outer database transaction.
    """
    _assert_write_auth_mode_supported()
    actor_uid = _require_human_actor(actor_user_id)
    clean_id = _parse_company_agent_uuid(automation_id)
    version = _require_company_version(expected_config_version)
    await verify_admin_account_standing(actor_uid)

    async with get_db_connection() as db_conn, db_conn.transaction():
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await _lock_and_assert_admin_role(cur, actor_uid)
        identity = await company_data_db.get_automation_owner_identity(
            clean_id, conn=db_conn
        )
        if not is_shared_company_agent(identity) or (
            identity is not None and identity.get("deleted_at") is not None
        ):
            raise_not_found("Automation")
        current = await auto_db.get_automation(
            clean_id, COMPANY_SYSTEM_USER_ID, conn=db_conn
        )
        if current is None:
            raise_not_found("Automation")
        try:
            update_kwargs = lifecycle.pause_update_fields(current)
        except lifecycle.AutomationRefusal as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        update_kwargs.pop("metadata", None)

        async def _reconcile(
            locked_row: Mapping[str, Any],
            effective_kwargs: dict[str, Any],
            _locked_conn: Any,
        ) -> None:
            assert_locked_company_agent(locked_row)
            _strip_company_protected_kwargs(effective_kwargs)
            lifecycle.apply_locked_pause_schedule(locked_row, effective_kwargs)

        try:
            with automation_history_context(
                actor_user_id=actor_uid,
                action="pause",
                expected_config_version=version,
                locked_row_reconciler=_reconcile,
                prelocked_pref_row={},
            ):
                updated = await auto_db.update_automation(
                    clean_id,
                    COMPANY_SYSTEM_USER_ID,
                    conn=db_conn,
                    **update_kwargs,
                )
        except AutomationVersionConflictError as exc:
            _raise_coded_error(409, "version_conflict", str(exc))
        except lifecycle.AutomationRefusal as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        if updated is None:
            raise_not_found("Automation")
        return updated


async def resume_company_agent_for_admin(
    actor_user_id: str,
    automation_id: str,
    *,
    expected_config_version: int,
) -> dict[str, Any]:
    """Resume one company agent for a verified admin under ``dalton_user_roles FOR SHARE``.

    Owns its outer database transaction.
    """
    _assert_write_auth_mode_supported()
    actor_uid = _require_human_actor(actor_user_id)
    clean_id = _parse_company_agent_uuid(automation_id)
    version = _require_company_version(expected_config_version)
    await verify_admin_account_standing(actor_uid)

    async with get_db_connection() as db_conn, db_conn.transaction():
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await _lock_and_assert_admin_role(cur, actor_uid)
        identity = await company_data_db.get_automation_owner_identity(
            clean_id, conn=db_conn
        )
        if not is_shared_company_agent(identity) or (
            identity is not None and identity.get("deleted_at") is not None
        ):
            raise_not_found("Automation")
        current = await auto_db.get_automation(
            clean_id, COMPANY_SYSTEM_USER_ID, conn=db_conn
        )
        if current is None:
            raise_not_found("Automation")
        try:
            update_kwargs = lifecycle.resume_update_fields(current)
        except lifecycle.AutomationRefusal as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        async def _reconcile(
            locked_row: Mapping[str, Any],
            effective_kwargs: dict[str, Any],
            _locked_conn: Any,
        ) -> None:
            assert_locked_company_agent(locked_row)
            _strip_company_protected_kwargs(effective_kwargs)
            lifecycle.apply_locked_resume_schedule(locked_row, effective_kwargs)

        try:
            with automation_history_context(
                actor_user_id=actor_uid,
                action="resume",
                expected_config_version=version,
                locked_row_reconciler=_reconcile,
                prelocked_pref_row={},
            ):
                updated = await auto_db.update_automation(
                    clean_id,
                    COMPANY_SYSTEM_USER_ID,
                    conn=db_conn,
                    **update_kwargs,
                )
        except AutomationVersionConflictError as exc:
            _raise_coded_error(409, "version_conflict", str(exc))
        except lifecycle.AutomationRefusal as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

        if updated is None:
            raise_not_found("Automation")
        return updated


async def delete_company_agent_for_admin(
    actor_user_id: str,
    automation_id: str,
    *,
    expected_config_version: int,
) -> AutomationResponse:
    """Soft-delete one company agent on the same connection holding ``dalton_user_roles FOR SHARE``.

    Owns its outer database transaction.
    """
    from src.dalton.services.automation_recycle import soft_delete_automation

    _assert_write_auth_mode_supported()
    actor_uid = _require_human_actor(actor_user_id)
    clean_id = _parse_company_agent_uuid(automation_id)
    version = _require_company_version(expected_config_version)
    await verify_admin_account_standing(actor_uid)

    async with get_db_connection() as db_conn, db_conn.transaction():
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await _lock_and_assert_admin_role(cur, actor_uid)
        deleted = await soft_delete_automation(
            clean_id,
            actor_user_id=actor_uid,
            expected_config_version=version,
            owner_user_id=None,
            company=True,
            prelocked_pref_row={},
            conn=db_conn,
        )
        if deleted is None:
            raise_not_found("Automation")
        return deleted


async def _require_cos_company_read_tier(
    caller_user_id: str | None,
    *,
    conn: Any = None,
) -> str:
    from src.dalton.access_tiers import get_user_tier

    uid = str(caller_user_id or "").strip()
    if not uid or is_company_system_user(uid):
        _raise_coded_error(403, "forbidden", "无权查看公司公共任务")
    tier = (
        await get_user_tier(uid, conn=conn)
        if conn is not None
        else await get_user_tier(uid)
    )
    if tier not in ("admin", "internal"):
        _raise_coded_error(403, "forbidden", "仅内部成员与管理员可查看公司公共任务")
    return uid


async def list_company_agents_for_cos(
    caller_user_id: str,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    conn: Any = None,
) -> dict[str, Any]:
    """List company agent automations (agent-only pagination) for internal/admin Chief of Staff reads."""
    from src.dalton.services.company_automations import (
        agent_needs_attention,
        populate_report_and_route_warnings,
    )
    from src.dalton.services.company_task_read import apply_viewer_company_dismissals
    from src.dalton.services.execution_delivery_status import (
        enrich_automations_with_delivery_summary,
    )
    from src.dalton.settings import is_dalton_enabled

    uid = await _require_cos_company_read_tier(caller_user_id, conn=conn)
    clean_status = (str(status).strip().lower() if status is not None else "") or None
    if clean_status is not None and clean_status not in _VALID_COS_LIST_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid status filter {status!r}; expected one of: active, paused, disabled, attention",
        )
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 100):
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise HTTPException(status_code=422, detail="offset must be >= 0")

    dismissals = await company_data_db.load_viewer_company_dismissals(uid, conn=conn)

    if clean_status == "attention":
        dalton_enabled = is_dalton_enabled()
        report_skill_regex: str | None = None
        if dalton_enabled:
            from src.dalton.services.report_delivery import report_skill_sql_regex

            report_skill_regex = report_skill_sql_regex()
        rows = await company_data_db.list_company_attention_agent_rows(
            dismissed_execution_ids=list(dismissals.keys()),
            include_dalton=dalton_enabled,
            report_skill_regex=report_skill_regex,
            conn=conn,
        )
        items = [company_agent_write_response(row) for row in rows]
        if items:
            apply_viewer_company_dismissals(items, dismissals)
            await enrich_automations_with_delivery_summary(items, conn=conn)
            await populate_report_and_route_warnings(items)
        filtered = [item for item in items if agent_needs_attention(item)]
        total = len(filtered)
        truncated = total > company_auto_db.ATTENTION_MAX_RESULTS
        capped = filtered[: company_auto_db.ATTENTION_MAX_RESULTS]
        page = capped[offset : offset + limit]
        return {
            "automations": page,
            "total": len(capped),
            "limit": limit,
            "offset": offset,
            "truncated": truncated,
        }

    rows, total = await company_auto_db.list_automations_for_scope_db(
        scope="company",
        caller_user_id=uid,
        status=clean_status,
        limit=limit,
        offset=offset,
        include_deleted=False,
        conn=conn,
    )
    items = [company_agent_write_response(row) for row in rows]
    if items:
        apply_viewer_company_dismissals(items, dismissals)
        await enrich_automations_with_delivery_summary(items, conn=conn)
        await populate_report_and_route_warnings(items)
    return {
        "automations": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": False,
    }


async def get_company_agent_for_cos(
    caller_user_id: str,
    automation_id: str,
    *,
    conn: Any = None,
) -> AutomationResponse:
    """Read one company agent automation for internal/admin Chief of Staff callers."""
    from src.dalton.services.company_automations import (
        populate_report_and_route_warnings,
    )
    from src.dalton.services.company_task_read import apply_viewer_company_dismissals
    from src.dalton.services.execution_delivery_status import (
        enrich_automations_with_delivery_summary,
    )

    uid = await _require_cos_company_read_tier(caller_user_id, conn=conn)
    clean_id = _parse_company_agent_uuid(automation_id)
    row = await company_data_db.get_company_agent_detail(clean_id, conn=conn)
    if row is None or row.get("deleted_at") is not None:
        raise_not_found("Automation")
    resp = company_agent_write_response(row)
    dismissals = await company_data_db.load_viewer_company_dismissals(uid, conn=conn)
    apply_viewer_company_dismissals([resp], dismissals)
    await enrich_automations_with_delivery_summary([resp], conn=conn)
    await populate_report_and_route_warnings([resp])
    return resp
