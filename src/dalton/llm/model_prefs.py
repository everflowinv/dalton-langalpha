"""Dalton model preference resolution, defaults, and write-path validation.

Precedence order for all Dalton model settings:
1. Current user's ``user_preferences.model_preference[key]``
2. Team credential holder's (first PM from ``src/dalton/credentials.py``) ``model_preference[key]``
3. ``src/dalton/dalton.yaml`` default (via ``get_dalton_settings()``)

Reads go through ``get_user_preferences`` (Redis-cached); no in-process cache is kept.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Set as AbstractSet
from contextvars import ContextVar
import copy
import logging
import re
from typing import Any, TypeVar

from src.dalton.channel_targets import ChannelTarget, parse_channel_target
from src.dalton.credentials import get_team_credential_holder_id
from src.dalton.profile import is_core_profile
from src.dalton.settings import get_assist_fallback_models, get_dalton_settings
from src.llms.preferences import TuningError
from src.server.database.user import get_user_preferences

logger = logging.getLogger(__name__)

DALTON_SINGLE_MODEL_KEYS: tuple[str, ...] = (
    "dalton_audit_model",
    "dalton_language_model",
    "dalton_assist_model",
)

DALTON_MODEL_LIST_KEYS: tuple[str, ...] = (
    "dalton_audit_fallback_models",
    "dalton_assist_fallback_models",
    "dalton_reviewer_models",
)

DALTON_TIMEOUT_KEY = "dalton_audit_timeout_s"
DALTON_NOTIFY_ENABLED_KEY = "dalton_notify_enabled"
DALTON_NOTIFY_TARGETS_KEY = "dalton_notify_targets"
DALTON_NOTIFY_OVERRIDES_KEY = "dalton_notify_overrides"
DALTON_NOTIFY_TARGET_LABELS_KEY = "dalton_notify_target_labels"
DALTON_NOTIFY_ROUTES_KEY = "dalton_notify_routes"

DALTON_MODEL_PREF_KEYS: tuple[str, ...] = (
    *DALTON_SINGLE_MODEL_KEYS,
    *DALTON_MODEL_LIST_KEYS,
    DALTON_TIMEOUT_KEY,
    DALTON_NOTIFY_ENABLED_KEY,
    DALTON_NOTIFY_TARGETS_KEY,
    DALTON_NOTIFY_OVERRIDES_KEY,
    DALTON_NOTIFY_TARGET_LABELS_KEY,
    DALTON_NOTIFY_ROUTES_KEY,
)

DALTON_AUDIT_TIMEOUT_MIN = 60
DALTON_AUDIT_TIMEOUT_MAX = 1800
DALTON_NOTIFY_LABEL_MAX_CHARS = 40

def _canonical_notify_target(target: object) -> ChannelTarget | None:
    """The target ``target`` names when it is already written in canonical form.

    Stored lists are read by prefix elsewhere, so a shorthand is not saved here.
    """
    if not isinstance(target, str):
        return None
    cleaned = target.strip()
    parsed = parse_channel_target(cleaned)
    if parsed is None or parsed.is_self or parsed.canonical != cleaned:
        return None
    return parsed


def is_valid_dalton_notify_target(target: str) -> bool:
    """Return True for a Feishu, Discord, or personal Weixin notify target."""
    return _canonical_notify_target(target) is not None


def is_dalton_chat_target(target: str) -> bool:
    """True when ``target`` is a Feishu group target (``feishu:chat:oc_<id>``).

    Discord channels are valid route targets, but they are not Feishu groups:
    naming one must not start Feishu group discovery.
    """
    parsed = _canonical_notify_target(target)
    return parsed is not None and parsed.platform == "feishu" and parsed.kind == "group"


def is_dalton_discord_channel_target(target: str) -> bool:
    """True for ``discord:channel:<5-32 digits>`` (an OpenClaw Discord channel id)."""
    parsed = _canonical_notify_target(target)
    return parsed is not None and parsed.platform == "discord" and parsed.kind == "group"


def is_dalton_weixin_user_target(target: str) -> bool:
    """True for ``weixin:user:<id>`` (a personal Weixin DM target)."""
    parsed = _canonical_notify_target(target)
    return parsed is not None and parsed.platform == "weixin"


def _route_target_skips_personal_list(target: str) -> bool:
    """Feishu groups and Discord channels ride on a route, not the personal DM list."""
    return is_dalton_chat_target(target) or is_dalton_discord_channel_target(target)


def is_valid_dalton_personal_target(target: str) -> bool:
    """A target a user may keep in their own list: a personal DM only (``feishu:user:``/``discord:user:``/``weixin:user:``).

    Group targets (``feishu:chat:``) and Discord channels never enter
    ``dalton_notify_targets``; they only appear inside an admin's route entries.
    """
    return (
        is_valid_dalton_notify_target(target)
        and not _route_target_skips_personal_list(target)
    )


def normalize_dalton_notify_label(raw: Any) -> str:
    """Strip control characters and clamp a target label to 40 chars ("" when nothing remains)."""
    if not isinstance(raw, str):
        return ""
    cleaned = "".join(ch for ch in raw.strip() if ch.isprintable())
    return cleaned[:DALTON_NOTIFY_LABEL_MAX_CHARS]


def _dedup_str_list(items: Iterable[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, str):
            continue
        val = raw.strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _normalize_stored_value(key: str, raw: Any) -> Any:
    """Normalize a stored preference value; return None when unset/empty/invalid."""
    if raw is None:
        return None
    if key in DALTON_SINGLE_MODEL_KEYS:
        if isinstance(raw, str):
            val = raw.strip()
            return val if val else None
        return None
    if key in DALTON_MODEL_LIST_KEYS:
        if isinstance(raw, list):
            deduped = _dedup_str_list(raw)
            return deduped if deduped else None
        if isinstance(raw, str) and raw.strip():
            return [raw.strip()]
        return None
    if key == DALTON_TIMEOUT_KEY:
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int) and DALTON_AUDIT_TIMEOUT_MIN <= raw <= DALTON_AUDIT_TIMEOUT_MAX:
            return raw
        return None
    if key == DALTON_NOTIFY_ENABLED_KEY:
        return raw if isinstance(raw, bool) else None
    if key == DALTON_NOTIFY_TARGETS_KEY:
        if isinstance(raw, list):
            return [t for t in _dedup_str_list(raw) if is_valid_dalton_personal_target(t)]
        if isinstance(raw, str) and is_valid_dalton_personal_target(raw.strip()):
            return [raw.strip()]
        return None
    if key == DALTON_NOTIFY_OVERRIDES_KEY:
        if isinstance(raw, Mapping):
            out_map: dict[str, bool] = {}
            for k, v in raw.items():
                if isinstance(k, str) and k.strip() and isinstance(v, bool):
                    out_map[k.strip()] = v
            return out_map
        return None
    if key == DALTON_NOTIFY_TARGET_LABELS_KEY:
        if isinstance(raw, Mapping):
            labels: dict[str, str] = {}
            for k, v in raw.items():
                if isinstance(k, str) and is_valid_dalton_notify_target(k.strip()):
                    label = normalize_dalton_notify_label(v)
                    if label:
                        labels[k.strip()] = label
            return labels or None
        return None
    if key == DALTON_NOTIFY_ROUTES_KEY:
        if isinstance(raw, Mapping):
            routes: dict[str, list[str]] = {}
            for k, v in raw.items():
                if isinstance(k, str) and k.strip() and isinstance(v, list):
                    # A stored entry that is no longer a valid target is dropped,
                    # never the route: an empty list is an explicit "deliver
                    # nowhere" route, distinct from a missing key (no route →
                    # all personal targets, or the category route underneath).
                    routes[k.strip()] = [
                        t for t in _dedup_str_list(v) if is_valid_dalton_notify_target(t)
                    ]
            return routes or None
        return None
    return raw


def dalton_model_default(key: str) -> Any:
    """Return the config-file (`dalton.yaml`) default for ``key``, or ``None`` if unconfigured."""
    settings = get_dalton_settings()
    if key == "dalton_audit_model":
        val = (settings.publish.audit_model or "").strip()
        return val or None
    if key == "dalton_language_model":
        # publish.language_model left empty means "same chain as the number
        # audit", so the fallback is resolved here and the Settings hint shows
        # the effective model rather than a blank.
        val = (settings.publish.language_model or "").strip()
        if val:
            return val
        return dalton_model_default("dalton_audit_model")
    if key == "dalton_audit_fallback_models":
        items = _dedup_str_list(settings.publish.audit_fallback_models or [])
        return items or None
    if key == "dalton_audit_timeout_s":
        timeout_val = getattr(settings.publish, "audit_timeout_s", None)
        if (
            isinstance(timeout_val, (int, float))
            and not isinstance(timeout_val, bool)
            and timeout_val > 0
        ):
            return timeout_val
        return None
    if key == "dalton_assist_model":
        val = (settings.models.assist_model or "").strip()
        return val or None
    if key == "dalton_assist_fallback_models":
        items = _dedup_str_list(get_assist_fallback_models())
        return items or None
    if key == "dalton_reviewer_models":
        items = _dedup_str_list(settings.publish.reviewer_models or [])
        return items or None
    return None


def get_dalton_system_defaults() -> dict[str, Any]:
    """Return all Dalton model defaults from ``dalton.yaml`` for the ``system_defaults`` payload."""
    audit_timeout = dalton_model_default("dalton_audit_timeout_s")
    return {
        "dalton_audit_model": dalton_model_default("dalton_audit_model") or "",
        "dalton_language_model": dalton_model_default("dalton_language_model") or "",
        "dalton_audit_fallback_models": list(
            dalton_model_default("dalton_audit_fallback_models") or []
        ),
        "dalton_audit_timeout_s": (
            int(audit_timeout)
            if isinstance(audit_timeout, float) and audit_timeout.is_integer()
            else (
                audit_timeout
                if isinstance(audit_timeout, (int, float))
                and not isinstance(audit_timeout, bool)
                and audit_timeout > 0
                else 300
            )
        ),
        "dalton_assist_model": dalton_model_default("dalton_assist_model") or "",
        "dalton_assist_fallback_models": list(
            dalton_model_default("dalton_assist_fallback_models") or []
        ),
        "dalton_reviewer_models": list(
            dalton_model_default("dalton_reviewer_models") or []
        ),
    }


async def _read_user_model_preference_map(user_id: str) -> Mapping[str, Any] | None:
    """Return ``user_id``'s ``model_preference`` mapping via ``get_user_preferences``, or ``None``."""
    try:
        row = await get_user_preferences(user_id)
    except RuntimeError as exc:
        if "pool is not open" in str(exc):
            return None
        raise
    if not isinstance(row, Mapping):
        return None
    mp = row.get("model_preference")
    return mp if isinstance(mp, Mapping) else None


def _filter_shadowed_by_custom_models(
    key: str,
    value: Any,
    custom_set: set[str],
) -> Any:
    """Drop candidates shadowed by ``custom_set`` so Dalton roles never route to a custom model."""
    if not custom_set or value is None:
        return value
    if key in DALTON_SINGLE_MODEL_KEYS:
        if value in custom_set:
            logger.warning("Ignoring %s=%r: shadowed by a custom model", key, value)
            return None
        return value
    if key in DALTON_MODEL_LIST_KEYS and isinstance(value, list):
        kept = [m for m in value if m not in custom_set]
        if len(kept) != len(value):
            logger.warning("Ignoring custom-shadowed entries in %s", key)
        return kept or None
    return value


async def _read_user_model_pref_key(
    user_id: str,
    key: str,
    *,
    caller_custom_set: set[str] | None = None,
) -> Any:
    """Read and normalize ``key`` from ``user_id``'s ``model_preference``, filtering custom-shadowed names."""
    mp = await _read_user_model_preference_map(user_id)
    if mp is None:
        return None
    value = _normalize_stored_value(key, mp.get(key))
    # The LLM call resolves model names as the caller, so only the caller's
    # custom_models can shadow an inherited value; the owner's own are used
    # only when there is no caller (system context).
    custom_set = (
        caller_custom_set
        if caller_custom_set is not None
        else _extract_custom_model_set(mp)
    )
    return _filter_shadowed_by_custom_models(key, value, custom_set)


def _without_models_missing_from_catalog(key: str, value: Any) -> Any:
    """Drop saved model names that are not in the current system catalog.

    ``model_resolves`` (availability) is the existing check. An empty preference
    map asks only whether the name is a merged-manifest key, so a leftover
    broker model is unset and resolution continues. When the manifest failed
    to load, that function keeps every name. Non-model keys are unchanged.
    """
    if value is None or key not in (*DALTON_SINGLE_MODEL_KEYS, *DALTON_MODEL_LIST_KEYS):
        return value
    from src.server.services.llm.availability import model_resolves

    if key in DALTON_SINGLE_MODEL_KEYS:
        if isinstance(value, str) and model_resolves({}, value):
            return value
        logger.warning("Ignoring %s=%r: not in the system model catalog", key, value)
        return None
    if isinstance(value, list):
        kept = [m for m in value if isinstance(m, str) and model_resolves({}, m)]
        if len(kept) != len(value):
            logger.warning("Ignoring catalog-missing entries in %s", key)
        return kept or None
    return None


async def dalton_model_pref(user_id: str | None, key: str) -> Any:
    """Resolve a Dalton model preference with precedence: user -> first PM holder -> dalton.yaml.

    Every candidate (from user, PM holder, or yaml) is checked against the actual
    caller's (`user_id`) `custom_models` so a caller's custom model never shadows
    a system model in `LLMService`. A user or PM model name that is not in the
    current catalog is treated as unset, and resolution continues.
    """
    if key == DALTON_NOTIFY_ENABLED_KEY:
        return await resolve_dalton_notify_enabled(user_id)
    if key == DALTON_NOTIFY_TARGETS_KEY:
        return await resolve_dalton_notify_targets(user_id)
    if key == DALTON_NOTIFY_OVERRIDES_KEY:
        return await resolve_dalton_notify_overrides(user_id)
    if key == DALTON_NOTIFY_TARGET_LABELS_KEY:
        return await resolve_dalton_notify_target_labels(user_id)
    if key == DALTON_NOTIFY_ROUTES_KEY:
        return await resolve_dalton_notify_routes(user_id)
    uid = (user_id or "").strip()
    caller_custom_set: set[str] = set()
    if uid:
        own_mp = await _read_user_model_preference_map(uid)
        if own_mp is not None:
            caller_custom_set = _extract_custom_model_set(own_mp)
            own_val = _without_models_missing_from_catalog(
                key,
                _filter_shadowed_by_custom_models(
                    key,
                    _normalize_stored_value(key, own_mp.get(key)),
                    caller_custom_set,
                ),
            )
            if own_val is not None:
                return own_val

    holder_id = (get_team_credential_holder_id() or "").strip()
    if holder_id and holder_id != uid:
        holder_val = _without_models_missing_from_catalog(
            key,
            await _read_user_model_pref_key(
                holder_id,
                key,
                caller_custom_set=caller_custom_set if uid else None,
            ),
        )
        if holder_val is not None:
            return holder_val

    return _filter_shadowed_by_custom_models(
        key,
        dalton_model_default(key),
        caller_custom_set,
    )


async def resolve_dalton_audit_model(user_id: str | None = None) -> str:
    """Resolve the figure audit primary model for ``user_id`` (empty string if unconfigured)."""
    val = await dalton_model_pref(user_id, "dalton_audit_model")
    if isinstance(val, str) and val.strip():
        return val.strip()
    if is_core_profile():
        from src.dalton.llm.role_policy import resolve_effective_role_model

        return await resolve_effective_role_model(role="audit", user_id=user_id)
    return ""


async def resolve_dalton_audit_fallback_models(user_id: str | None = None) -> list[str]:
    """Resolve the figure audit fallback model list for ``user_id``."""
    val = await dalton_model_pref(user_id, "dalton_audit_fallback_models")
    return list(val) if isinstance(val, list) else []


async def resolve_dalton_audit_timeout_s(user_id: str | None = None) -> int | float:
    """Resolve the figure audit timeout (seconds) for ``user_id``."""
    val = await dalton_model_pref(user_id, "dalton_audit_timeout_s")
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
        return val
    return 300.0


async def resolve_dalton_language_model(user_id: str | None = None) -> str:
    """Resolve the language-review model for ``user_id`` (empty string if unconfigured)."""
    val = await dalton_model_pref(user_id, "dalton_language_model")
    if isinstance(val, str) and val.strip():
        return val.strip()
    if is_core_profile():
        from src.dalton.llm.role_policy import resolve_effective_role_model

        return await resolve_effective_role_model(role="language", user_id=user_id)
    return ""


async def resolve_dalton_assist_model(user_id: str | None = None) -> str:
    """Resolve the auxiliary JSON task (assist) primary model for ``user_id``."""
    val = await dalton_model_pref(user_id, "dalton_assist_model")
    if isinstance(val, str) and val.strip():
        return val.strip()
    if is_core_profile():
        from src.dalton.llm.role_policy import resolve_effective_role_model

        return await resolve_effective_role_model(role="assist", user_id=user_id)
    return ""


async def resolve_dalton_assist_fallback_models(user_id: str | None = None) -> list[str]:
    """Resolve the auxiliary JSON task (assist) fallback model list for ``user_id``."""
    val = await dalton_model_pref(user_id, "dalton_assist_fallback_models")
    return list(val) if isinstance(val, list) else []


async def resolve_dalton_reviewer_models(user_id: str | None = None) -> list[str]:
    """Resolve the ordered independent reviewer candidate model list for ``user_id``."""
    val = await dalton_model_pref(user_id, "dalton_reviewer_models")
    return list(val) if isinstance(val, list) else []


async def _read_user_preferences(
    uid: str,
    *,
    conn: Any = None,
    cached: bool = True,
) -> Mapping[str, Any] | None:
    if conn is None and cached is True:
        return await get_user_preferences(uid)
    kwargs: dict[str, Any] = {}
    if not cached:
        kwargs["cached"] = False
    if conn is not None:
        kwargs["conn"] = conn
    return await get_user_preferences(uid, **kwargs)


async def resolve_dalton_notify_enabled(
    user_id: str | None = None,
    *,
    conn: Any = None,
    cached: bool = True,
) -> bool:
    """Resolve per-user Feishu/Discord notification master switch (default ``False``, isolated per user)."""
    uid = (user_id or "").strip()
    if not uid:
        return False
    try:
        row = await _read_user_preferences(uid, conn=conn, cached=cached)
    except RuntimeError as exc:
        if "pool is not open" in str(exc):
            return False
        raise
    if not isinstance(row, Mapping):
        return False
    for bag_key in ("model_preference", "other_preference"):
        bag = row.get(bag_key)
        if isinstance(bag, Mapping) and DALTON_NOTIFY_ENABLED_KEY in bag:
            normalized = _normalize_stored_value(
                DALTON_NOTIFY_ENABLED_KEY, bag.get(DALTON_NOTIFY_ENABLED_KEY)
            )
            return bool(normalized) if isinstance(normalized, bool) else False
    return False


async def resolve_dalton_notify_targets(
    user_id: str | None = None,
    *,
    conn: Any = None,
    cached: bool = True,
) -> list[str]:
    """Resolve per-user notification targets for ``user_id`` (isolated per user, never inherited)."""
    uid = (user_id or "").strip()
    if not uid:
        return []
    try:
        row = await _read_user_preferences(uid, conn=conn, cached=cached)
    except RuntimeError as exc:
        if "pool is not open" in str(exc):
            return []
        raise
    if not isinstance(row, Mapping):
        return []
    for bag_key in ("model_preference", "other_preference"):
        bag = row.get(bag_key)
        if isinstance(bag, Mapping) and DALTON_NOTIFY_TARGETS_KEY in bag:
            normalized = _normalize_stored_value(
                DALTON_NOTIFY_TARGETS_KEY, bag.get(DALTON_NOTIFY_TARGETS_KEY)
            )
            return list(normalized) if isinstance(normalized, list) else []
    return []


async def resolve_dalton_notify_overrides(
    user_id: str | None = None,
    *,
    conn: Any = None,
    cached: bool = True,
) -> dict[str, bool]:
    """Resolve per-user automation notification overrides ``{automation_name_or_category: bool}``."""
    return await _resolve_notify_pref_map(
        user_id,
        DALTON_NOTIFY_OVERRIDES_KEY,
        # Pre-migration rows keep their copy under other_preference.
        bags=("model_preference", "other_preference"),
        conn=conn,
        cached=cached,
    )


async def resolve_dalton_notify_target_labels(
    user_id: str | None = None,
    *,
    conn: Any = None,
    cached: bool = True,
) -> dict[str, str]:
    """Resolve per-user notify target labels ``{target: label}``."""
    return await _resolve_notify_pref_map(
        user_id,
        DALTON_NOTIFY_TARGET_LABELS_KEY,
        conn=conn,
        cached=cached,
    )


async def resolve_dalton_notify_routes(
    user_id: str | None = None,
    *,
    conn: Any = None,
    cached: bool = True,
) -> dict[str, list[str]]:
    """Resolve per-task notify routes ``{automation_name_or_category: [target, ...]}``."""
    return await _resolve_notify_pref_map(
        user_id,
        DALTON_NOTIFY_ROUTES_KEY,
        conn=conn,
        cached=cached,
    )


async def _resolve_notify_pref_map(
    user_id: str | None,
    key: str,
    *,
    bags: tuple[str, ...] = ("model_preference",),
    conn: Any = None,
    cached: bool = True,
) -> dict[str, Any]:
    """Read a notify mapping preference for ``user_id`` from the given bags (never inherited).

    The routes and labels keys are model_preference-only: a value under
    ``other_preference`` was never written by a legal path (the write side
    refuses it), so reading it back would only honor a bypass. The older
    targets/overrides keys keep their two-bag read for pre-migration rows.
    """
    uid = (user_id or "").strip()
    empty: dict[str, Any] = {}
    if not uid:
        return empty
    try:
        row = await _read_user_preferences(uid, conn=conn, cached=cached)
    except RuntimeError as exc:
        if "pool is not open" in str(exc):
            return empty
        raise
    if not isinstance(row, Mapping):
        return empty
    for bag_key in bags:
        bag = row.get(bag_key)
        if isinstance(bag, Mapping) and key in bag:
            normalized = _normalize_stored_value(key, bag.get(key))
            return dict(normalized) if isinstance(normalized, Mapping) else empty
    return empty


resolve_audit_model = resolve_dalton_audit_model
resolve_audit_fallback_models = resolve_dalton_audit_fallback_models
resolve_audit_timeout_s = resolve_dalton_audit_timeout_s
resolve_reviewer_models = resolve_dalton_reviewer_models
resolve_notify_enabled = resolve_dalton_notify_enabled
resolve_notify_targets = resolve_dalton_notify_targets
resolve_notify_overrides = resolve_dalton_notify_overrides
resolve_notify_target_labels = resolve_dalton_notify_target_labels
resolve_notify_routes = resolve_dalton_notify_routes


def _build_catalog_model_set(
    catalog_models: Mapping[str, Any] | Iterable[str] | None,
) -> set[str]:
    """Return the set of system catalog model names (excluding user ``custom_models``)."""
    if catalog_models is None:
        # Preference saves are rare and must see a just-added team model, so read
        # the PG-confirmed catalog here rather than the worker's in-memory copy.
        from src.llms.llm import LLM

        mc = LLM.get_model_config()
        return set(((mc.llm_config if mc is not None else None) or {}).keys())
    if isinstance(catalog_models, Mapping):
        return {str(k) for k in catalog_models.keys()}
    return {str(k) for k in catalog_models}


def _extract_custom_model_set(
    effective_model_preference: Mapping[str, Any] | None,
) -> set[str]:
    """Extract custom model names from the post-patch ``effective`` ``model_preference``."""
    custom_set: set[str] = set()
    if not isinstance(effective_model_preference, Mapping):
        return custom_set
    custom_list = effective_model_preference.get("custom_models")
    if isinstance(custom_list, list):
        for entry in custom_list:
            if isinstance(entry, Mapping):
                cname = str(entry.get("name") or "").strip()
                if cname:
                    custom_set.add(cname)
    return custom_set


def validate_dalton_model_preferences(
    model_preference: dict[str, Any],
    catalog_models: Mapping[str, Any] | Iterable[str] | None = None,
    effective_model_preference: Mapping[str, Any] | None = None,
    stored_model_preference: Mapping[str, Any] | None = None,
    *,
    bound_dm_targets: AbstractSet[str] | None = None,
    skip_task_dm_list_check: bool = False,
) -> None:
    """Validate and normalize ``dalton_*`` keys in ``model_preference`` in-place.

    Uses the post-patch ``effective_model_preference`` (never unioning stale
    stored ``custom_models`` with the incoming patch) and rejects user-defined
    ``custom_models`` with a Chinese reason because team colleagues cannot
    inherit a PM's custom model definition.
    """
    if not isinstance(model_preference, dict):
        return
    present_keys = [k for k in DALTON_MODEL_PREF_KEYS if k in model_preference]
    if not present_keys:
        return
    effective_bag = (
        effective_model_preference
        if isinstance(effective_model_preference, Mapping)
        else model_preference
    )

    from src.dalton.llm.role_policy import is_forbidden_for_roles

    has_model_keys = any(
        k in model_preference
        for k in (*DALTON_SINGLE_MODEL_KEYS, *DALTON_MODEL_LIST_KEYS)
    )
    catalog_set = _build_catalog_model_set(catalog_models) if has_model_keys else set()
    custom_set = _extract_custom_model_set(effective_bag) if has_model_keys else set()

    def _check_system_model(field_key: str, model_name: str) -> None:
        if model_name in custom_set or model_name not in catalog_set:
            if model_name in custom_set:
                raise TuningError(
                    field_key,
                    f"{field_key}: 不支持自定义模型 '{model_name}'（自定义模型无法被团队其他成员继承，请选择系统目录中的模型）",
                )
            raise TuningError(
                field_key,
                f"{field_key}: 模型 '{model_name}' 不在系统模型目录中（不支持自定义模型或未知模型，not in catalog）",
            )
        if is_forbidden_for_roles(model_name):
            raise TuningError(
                field_key,
                f"{field_key}: 模型 '{model_name}' 禁止用于 Dalton 角色（forbidden for Dalton roles）",
            )

    for key in DALTON_SINGLE_MODEL_KEYS:
        if key not in model_preference:
            continue
        raw = model_preference[key]
        if raw is None:
            continue
        if not isinstance(raw, str):
            raise TuningError(key, f"{key} 必须为模型名称字符串或 null")
        val = raw.strip()
        if not val:
            model_preference[key] = None
            continue
        _check_system_model(key, val)
        model_preference[key] = val

    for key in DALTON_MODEL_LIST_KEYS:
        if key not in model_preference:
            continue
        raw = model_preference[key]
        if raw is None:
            continue
        if not isinstance(raw, list):
            raise TuningError(key, f"{key} 必须为模型名称数组或 null")
        deduped: list[str] = []
        seen: set[str] = set()
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise TuningError(
                    key, f"{key} 列表项必须为非空模型名称字符串"
                )
            m = item.strip()
            _check_system_model(key, m)
            if m not in seen:
                seen.add(m)
                deduped.append(m)
        model_preference[key] = deduped

    if DALTON_TIMEOUT_KEY in model_preference:
        raw_timeout = model_preference[DALTON_TIMEOUT_KEY]
        if raw_timeout is None or raw_timeout == "":
            model_preference[DALTON_TIMEOUT_KEY] = None
        elif isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int):
            raise TuningError(
                DALTON_TIMEOUT_KEY,
                f"{DALTON_TIMEOUT_KEY} 必须为 {DALTON_AUDIT_TIMEOUT_MIN}–{DALTON_AUDIT_TIMEOUT_MAX} 之间的整数",
            )
        elif not (DALTON_AUDIT_TIMEOUT_MIN <= raw_timeout <= DALTON_AUDIT_TIMEOUT_MAX):
            raise TuningError(
                DALTON_TIMEOUT_KEY,
                f"{DALTON_TIMEOUT_KEY} 必须在 {DALTON_AUDIT_TIMEOUT_MIN}–{DALTON_AUDIT_TIMEOUT_MAX} 秒之间",
            )

    if DALTON_NOTIFY_ENABLED_KEY in model_preference:
        raw_enabled = model_preference[DALTON_NOTIFY_ENABLED_KEY]
        if raw_enabled is None:
            model_preference[DALTON_NOTIFY_ENABLED_KEY] = None
        elif not isinstance(raw_enabled, bool):
            raise TuningError(
                DALTON_NOTIFY_ENABLED_KEY,
                f"{DALTON_NOTIFY_ENABLED_KEY} 必须为布尔值（true/false）",
            )

    if DALTON_NOTIFY_TARGETS_KEY in model_preference:
        raw_targets = model_preference[DALTON_NOTIFY_TARGETS_KEY]
        if raw_targets is None:
            model_preference[DALTON_NOTIFY_TARGETS_KEY] = None
        elif not isinstance(raw_targets, list):
            raise TuningError(
                DALTON_NOTIFY_TARGETS_KEY,
                f"{DALTON_NOTIFY_TARGETS_KEY} 必须为字符串列表（如 feishu:user:ou_xxx、discord:user:123 或 weixin:user:<id>）",
            )
        else:
            deduped_targets: list[str] = []
            seen_targets: set[str] = set()
            for item in raw_targets:
                if not isinstance(item, str) or not is_valid_dalton_personal_target(item):
                    raise TuningError(
                        DALTON_NOTIFY_TARGETS_KEY,
                        f"{DALTON_NOTIFY_TARGETS_KEY}: 个人目标格式无效 {item!r}，仅支持 feishu:user:<open_id>、discord:user:<数字id> 或 weixin:user:<id>（飞书群由内部成员在任务路由中选择）",
                    )
                cleaned_target = item.strip()
                if cleaned_target not in seen_targets:
                    seen_targets.add(cleaned_target)
                    deduped_targets.append(cleaned_target)
            model_preference[DALTON_NOTIFY_TARGETS_KEY] = deduped_targets

    if DALTON_NOTIFY_OVERRIDES_KEY in model_preference:
        raw_overrides = model_preference[DALTON_NOTIFY_OVERRIDES_KEY]
        if raw_overrides is None:
            model_preference[DALTON_NOTIFY_OVERRIDES_KEY] = None
        elif not isinstance(raw_overrides, Mapping):
            raise TuningError(
                DALTON_NOTIFY_OVERRIDES_KEY,
                f"{DALTON_NOTIFY_OVERRIDES_KEY} 必须为任务名或类别到布尔值的映射对象",
            )
        else:
            normalized_overrides: dict[str, bool | None] = {}
            for k, v in raw_overrides.items():
                if not isinstance(k, str) or not k.strip() or (v is not None and not isinstance(v, bool)):
                    raise TuningError(
                        DALTON_NOTIFY_OVERRIDES_KEY,
                        f"{DALTON_NOTIFY_OVERRIDES_KEY}: 键必须为非空字符串且值必须为布尔值或 null",
                    )
                normalized_overrides[k.strip()] = v
            model_preference[DALTON_NOTIFY_OVERRIDES_KEY] = normalized_overrides

    if DALTON_NOTIFY_TARGET_LABELS_KEY in model_preference:
        raw_labels = model_preference[DALTON_NOTIFY_TARGET_LABELS_KEY]
        if raw_labels is None:
            model_preference[DALTON_NOTIFY_TARGET_LABELS_KEY] = None
        elif not isinstance(raw_labels, Mapping):
            raise TuningError(
                DALTON_NOTIFY_TARGET_LABELS_KEY,
                f"{DALTON_NOTIFY_TARGET_LABELS_KEY} 必须为推送目标到别名字符串的映射对象",
            )
        else:
            normalized_labels: dict[str, str | None] = {}
            for k, v in raw_labels.items():
                if not isinstance(k, str) or not is_valid_dalton_notify_target(k.strip()):
                    raise TuningError(
                        DALTON_NOTIFY_TARGET_LABELS_KEY,
                        f"{DALTON_NOTIFY_TARGET_LABELS_KEY}: 键必须是合法推送目标（feishu:user:<open_id>、feishu:chat:<chat_id>、discord:user:<数字id>、discord:channel:<数字id> 或 weixin:user:<id>）",
                    )
                if v is None:
                    normalized_labels[k.strip()] = None
                    continue
                if not isinstance(v, str):
                    raise TuningError(
                        DALTON_NOTIFY_TARGET_LABELS_KEY,
                        f"{DALTON_NOTIFY_TARGET_LABELS_KEY}: 别名必须为字符串或 null",
                    )
                label = normalize_dalton_notify_label(v)
                # A label that cleans down to "" is the same as no label: null
                # deletes the key under the column's deep-merge semantics.
                normalized_labels[k.strip()] = label or None
            model_preference[DALTON_NOTIFY_TARGET_LABELS_KEY] = normalized_labels

    if DALTON_NOTIFY_ROUTES_KEY in model_preference:
        raw_routes = model_preference[DALTON_NOTIFY_ROUTES_KEY]
        if raw_routes is None:
            model_preference[DALTON_NOTIFY_ROUTES_KEY] = None
        elif not isinstance(raw_routes, Mapping):
            raise TuningError(
                DALTON_NOTIFY_ROUTES_KEY,
                f"{DALTON_NOTIFY_ROUTES_KEY} 必须为任务名或类别到推送目标列表的映射对象",
            )
        else:
            normalized_routes: dict[str, list[str] | None] = {}
            for k, v in raw_routes.items():
                if not isinstance(k, str) or not k.strip() or (v is not None and not isinstance(v, list)):
                    raise TuningError(
                        DALTON_NOTIFY_ROUTES_KEY,
                        f"{DALTON_NOTIFY_ROUTES_KEY}: 键必须为非空字符串且值必须为推送目标列表或 null",
                    )
                if v is None:
                    normalized_routes[k.strip()] = None
                    continue
                kept: list[str] = []
                seen_route_targets: set[str] = set()
                for item in v:
                    if not isinstance(item, str) or not is_valid_dalton_notify_target(item):
                        raise TuningError(
                            DALTON_NOTIFY_ROUTES_KEY,
                            f"{DALTON_NOTIFY_ROUTES_KEY}: 目标格式无效 {item!r}，仅支持 feishu:user:<open_id>、feishu:chat:<chat_id>、discord:user:<数字id>、discord:channel:<数字id> 或 weixin:user:<id>",
                        )
                    cleaned_route_target = item.strip()
                    if cleaned_route_target not in seen_route_targets:
                        seen_route_targets.add(cleaned_route_target)
                        kept.append(cleaned_route_target)
                # An empty list is stored as-is: an explicit "deliver nowhere"
                # route. Only null deletes the key (no route → fall back to the
                # category route or all personal targets).
                normalized_routes[k.strip()] = kept
            model_preference[DALTON_NOTIFY_ROUTES_KEY] = normalized_routes

    _validate_and_prune_notify_target_refs(
        model_preference,
        effective_bag,
        stored_model_preference,
        bound_dm_targets=bound_dm_targets,
        skip_task_dm_list_check=skip_task_dm_list_check,
    )


async def load_bound_dm_targets(
    user_id: str | None,
    *,
    conn: Any = None,
) -> set[str]:
    """Return canonical DM targets bound to ``user_id`` (new table for Weixin, identities for others)."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        return set()
    from psycopg.rows import dict_row
    from src.dalton.capabilities import CapabilityId, has_capability
    from src.server.database.pool import get_db_connection

    wx_enabled = has_capability(CapabilityId.CHANNEL_WEIXIN)

    async def _query_rows(db_conn: Any) -> list[Any]:
        out_rows: list[Any] = []
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT platform, platform_user_id
                FROM dalton_channel_identities
                WHERE user_id = %s AND platform <> 'weixin'
                """,
                (cleaned_uid,),
            )
            fetched = await cur.fetchall()
            if isinstance(fetched, list):
                out_rows.extend(fetched)
            if wx_enabled:
                try:
                    await cur.execute(
                        """
                        SELECT 'weixin' AS platform, ilink_user_id AS platform_user_id
                        FROM dalton_channel_weixin_accounts
                        WHERE user_id = %s
                          AND status = 'active'
                          AND ilink_user_id IS NOT NULL
                        """,
                        (cleaned_uid,),
                    )
                    wx_fetched = await cur.fetchall()
                    if isinstance(wx_fetched, list):
                        out_rows.extend(wx_fetched)
                except Exception:
                    pass
        return out_rows

    try:
        if conn is not None:
            if not callable(getattr(conn, "cursor", None)):
                return set()
            rows = await _query_rows(conn)
        else:
            async with get_db_connection() as owned_conn:
                rows = await _query_rows(owned_conn)
    except Exception:
        return set()

    if not isinstance(rows, list):
        return set()
    bound: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        plat = str(row.get("platform") or "").strip().lower()
        puid = str(row.get("platform_user_id") or "").strip()
        if plat == "weixin" and not wx_enabled:
            continue
        if plat in {"feishu", "discord", "weixin"} and puid:
            bound.add(f"{plat}:user:{puid}")
    return bound


def _validate_and_prune_notify_target_refs(
    model_preference: dict[str, Any],
    effective_bag: Mapping[str, Any],
    stored_bag: Mapping[str, Any] | None = None,
    *,
    bound_dm_targets: AbstractSet[str] | None = None,
    skip_task_dm_list_check: bool = False,
) -> None:
    """Cross-check patch routes' personal targets and drop stale personal refs in-place.

    A route entry may name personal targets and (for admins) group targets. Only
    the personal side is checked here: it must be in the effective target list,
    and when this patch changes that list, deleted personal targets are cleaned
    out of routes and labels as a per-task cleanup patch. A route that cleans
    down to nothing is written as an explicit empty list — the task delivers
    nowhere — because ``null`` would mean "no route" and widen delivery back to
    every personal target (or the category route underneath). Group targets are
    skipped — they never belong to the personal list, and their permission and
    existence checks need the user's identity and the discovery API
    (``validate_dalton_notify_routes_for_user``). Stored routes naming a
    personal target the user dropped are a deletion to clean up, not a refusal
    — otherwise removing a target could never land.
    """
    effective_targets_raw = effective_bag.get(DALTON_NOTIFY_TARGETS_KEY)
    effective_targets = (
        [str(t).strip() for t in effective_targets_raw if isinstance(t, str) and t.strip()]
        if isinstance(effective_targets_raw, list)
        else []
    )
    target_set = set(effective_targets)

    # The merged view of the routes/labels maps the column will hold once this
    # patch lands: the stored sub-keys with the patch's own on top (a `None`
    # sub-key in the patch deletes that entry). The patch side is the
    # *normalized* map from above — its keys are stripped, so `" T "` in the
    # request overrides stored `T` instead of coexisting with it and letting
    # the stale entry win. `effective_bag` alone can't show this when the patch
    # replaces one of these maps wholesale, so the stored bag rides along
    # (users.py passes it, the same hand-off `_clear_unhonored_efforts` uses
    # for profiles); when the patch names no map at all, the effective value is
    # the stored one and serves as the current side.
    normalized_patch_routes = model_preference.get(DALTON_NOTIFY_ROUTES_KEY)
    current_routes = (
        normalized_patch_routes
        if isinstance(normalized_patch_routes, Mapping)
        else effective_bag.get(DALTON_NOTIFY_ROUTES_KEY)
    )
    merged_routes_view = _merged_map_view(
        stored_bag.get(DALTON_NOTIFY_ROUTES_KEY) if isinstance(stored_bag, Mapping) else None,
        current_routes,
    )
    normalized_patch_labels = model_preference.get(DALTON_NOTIFY_TARGET_LABELS_KEY)
    current_labels = (
        normalized_patch_labels
        if isinstance(normalized_patch_labels, Mapping)
        else effective_bag.get(DALTON_NOTIFY_TARGET_LABELS_KEY)
    )
    merged_labels_view = _merged_map_view(
        stored_bag.get(DALTON_NOTIFY_TARGET_LABELS_KEY) if isinstance(stored_bag, Mapping) else None,
        current_labels,
    )

    stored_targets_raw = (
        stored_bag.get(DALTON_NOTIFY_TARGETS_KEY)
        if isinstance(stored_bag, Mapping)
        else None
    )
    stored_target_set = (
        {t.strip() for t in stored_targets_raw if isinstance(t, str) and t.strip()}
        if isinstance(stored_targets_raw, list)
        else set()
    )
    stored_routes_raw = (
        stored_bag.get(DALTON_NOTIFY_ROUTES_KEY)
        if isinstance(stored_bag, Mapping)
        else None
    )

    def _stored_route_targets_for(key: str) -> set[str]:
        if not isinstance(stored_routes_raw, Mapping):
            return set()
        for raw_k, raw_v in stored_routes_raw.items():
            if isinstance(raw_k, str) and raw_k.strip() == key and isinstance(raw_v, list):
                return {t.strip() for t in raw_v if isinstance(t, str) and t.strip()}
        return set()

    patched_targets = model_preference.get(DALTON_NOTIFY_TARGETS_KEY)
    if isinstance(patched_targets, list) and bound_dm_targets is not None:
        for item in patched_targets:
            cleaned_item = item.strip() if isinstance(item, str) else ""
            if (
                is_dalton_weixin_user_target(cleaned_item)
                and cleaned_item not in bound_dm_targets
                and cleaned_item not in stored_target_set
            ):
                raise TuningError(
                    DALTON_NOTIFY_TARGETS_KEY,
                    f"{DALTON_NOTIFY_TARGETS_KEY}: 个人微信目标 {cleaned_item!r} 必须是当前账号已连接并激活的个人微信",
                )

    patched_routes = model_preference.get(DALTON_NOTIFY_ROUTES_KEY)
    if isinstance(patched_routes, Mapping):
        for route_key, route_targets in patched_routes.items():
            if not isinstance(route_targets, list):
                continue
            cleaned_rk = route_key.strip() if isinstance(route_key, str) else ""
            is_task_route = cleaned_rk.startswith("automation:")
            existing_route_set = _stored_route_targets_for(cleaned_rk)
            for item in route_targets:
                cleaned_item = item.strip() if isinstance(item, str) else ""
                if not cleaned_item or _route_target_skips_personal_list(cleaned_item):
                    continue
                if is_dalton_weixin_user_target(cleaned_item):
                    if cleaned_item in existing_route_set:
                        continue
                    if bound_dm_targets is not None:
                        if cleaned_item in bound_dm_targets:
                            continue
                        raise TuningError(
                            DALTON_NOTIFY_ROUTES_KEY,
                            f"{DALTON_NOTIFY_ROUTES_KEY}: 路由中的个人微信目标 {cleaned_item!r} 必须是当前账号已连接并激活的个人微信",
                        )
                    if cleaned_item in target_set or (is_task_route and skip_task_dm_list_check):
                        continue
                    raise TuningError(
                        DALTON_NOTIFY_ROUTES_KEY,
                        f"{DALTON_NOTIFY_ROUTES_KEY}: 路由中的个人微信目标 {cleaned_item!r} 必须是当前账号已连接并激活的个人微信",
                    )
                if cleaned_item not in target_set:
                    if is_task_route and (
                        skip_task_dm_list_check
                        or (bound_dm_targets is not None and cleaned_item in bound_dm_targets)
                    ):
                        continue
                    raise TuningError(
                        DALTON_NOTIFY_ROUTES_KEY,
                        f"{DALTON_NOTIFY_ROUTES_KEY}: 路由中的个人目标 {cleaned_item!r} 不在当前推送目标列表中",
                    )

    # Cleanup only applies when this patch changes the target list: without a
    # new list there is nothing removed to clean up after.
    if DALTON_NOTIFY_TARGETS_KEY not in model_preference:
        return

    preserved_task_dm_targets: set[str] = set()
    if isinstance(merged_routes_view, Mapping):
        route_cleanup: dict[str, list[str] | None] = {}
        for route_key, route_targets in merged_routes_view.items():
            if not isinstance(route_key, str) or not route_key.strip() or not isinstance(route_targets, list):
                continue
            cleaned_rk = route_key.strip()
            original = [
                str(t).strip() for t in route_targets if isinstance(t, str) and t.strip()
            ]
            if cleaned_rk.startswith("automation:"):
                # Task-scoped routes keep their DM targets independently of the global personal list.
                for t in original:
                    if not _route_target_skips_personal_list(t):
                        preserved_task_dm_targets.add(t)
                continue
            # Personal entries must survive in the new list; group entries and
            # caller's active personal Weixin route entries stay untouched.
            kept: list[str] = []
            for t in original:
                if _route_target_skips_personal_list(t) or t in target_set:
                    kept.append(t)
                elif is_dalton_weixin_user_target(t) and (
                    bound_dm_targets is None or t in bound_dm_targets
                ):
                    kept.append(t)
                    preserved_task_dm_targets.add(t)
            if kept != original:
                # An emptied route is `[]` (deliver nowhere), never null.
                route_cleanup[cleaned_rk] = kept
        if route_cleanup:
            merged = dict(patched_routes) if isinstance(patched_routes, Mapping) else {}
            merged.update(route_cleanup)
            model_preference[DALTON_NOTIFY_ROUTES_KEY] = merged

    if isinstance(merged_labels_view, Mapping):
        label_cleanup: dict[str, None] = {}
        for label_target in merged_labels_view:
            cleaned_key = label_target.strip() if isinstance(label_target, str) else ""
            if (
                cleaned_key
                and not _route_target_skips_personal_list(cleaned_key)
                and cleaned_key not in target_set
                and cleaned_key not in preserved_task_dm_targets
            ):
                label_cleanup[cleaned_key] = None
        if label_cleanup:
            patched_labels = model_preference.get(DALTON_NOTIFY_TARGET_LABELS_KEY)
            merged_labels = (
                dict(patched_labels) if isinstance(patched_labels, Mapping) else {}
            )
            merged_labels.update(label_cleanup)
            model_preference[DALTON_NOTIFY_TARGET_LABELS_KEY] = merged_labels


def _merged_map_view(
    stored: Any,
    current: Any,
) -> Any:
    """The sub-key-merged view of a stored map and the value effective now.

    ``current`` (from the one-level effective bag) is the patch's whole map
    when the patch sets the key, else the stored one. Re-merging here restores
    the entries the patch did not name, and honors a ``None`` sub-entry in the
    patch as a deletion, mirroring the column's jsonb deep merge.
    """
    if not isinstance(stored, Mapping):
        return current
    if not isinstance(current, Mapping):
        return current
    merged = dict(stored)
    for key, value in current.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def _is_group_or_channel_target(target: str) -> bool:
    return is_dalton_chat_target(target) or is_dalton_discord_channel_target(target)


def _rest_group_targets_in_changed_routes(
    submitted_routes: Mapping[str, Any] | None,
    stored_routes: Mapping[str, Any] | None = None,
) -> bool:
    """True when any newly added or modified route entry contains a group/channel target."""
    if not isinstance(submitted_routes, Mapping):
        return False
    for raw_k, raw_v in submitted_routes.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, list):
            continue
        rk = raw_k.strip()
        if not rk:
            continue
        new_targets = _dedup_str_list(raw_v)
        if not any(_is_group_or_channel_target(t) for t in new_targets):
            continue
        if not isinstance(stored_routes, Mapping):
            return True
        old_raw = stored_routes.get(rk)
        old_targets = _dedup_str_list(old_raw) if isinstance(old_raw, list) else []
        if new_targets != old_targets:
            return True
    return False


async def _enforce_rest_group_target_restriction(
    user_id: str | None,
    submitted_routes: Mapping[str, Any] | None,
    stored_routes: Mapping[str, Any] | None = None,
) -> None:
    """Reject non-admin REST writes containing group/channel targets on any effective route key."""
    from src.dalton.settings import is_dalton_enabled

    if not is_dalton_enabled():
        return
    if not _rest_group_targets_in_changed_routes(submitted_routes, stored_routes):
        return
    from fastapi import HTTPException
    from src.dalton.access_tiers import get_user_tier
    from src.dalton.services.report_delivery import REST_GROUP_TARGET_FORBIDDEN_MESSAGE

    tier = await get_user_tier(user_id)
    if tier != "admin":
        raise HTTPException(
            status_code=403,
            detail=REST_GROUP_TARGET_FORBIDDEN_MESSAGE,
        )


_PENDING_ROUTE_CHANGES_VAR: ContextVar[list[tuple[Any, dict[str, Any]]]] = ContextVar(
    "dalton_pending_report_route_changes", default=[]
)


def has_pending_report_route_changes() -> bool:
    """Return True when the current request has validated report route changes."""
    return bool(_PENDING_ROUTE_CHANGES_VAR.get())


async def record_pending_report_route_changes_in_tx(
    conn: Any,
    *,
    pref_row: Mapping[str, Any] | None = None,
) -> None:
    """Write ``route_update`` audit history and claim 10m admin-notify slot inside the current tx."""
    pending = _PENDING_ROUTE_CHANGES_VAR.get()
    if not pending:
        return
    from src.dalton.services.report_delivery import (
        append_report_delivery_route_audit_in_tx,
        claim_admin_group_notice_slot,
    )

    for change, _auto in pending:
        if change.requires_admin_group_notice:
            change.admin_notify_claimed = await claim_admin_group_notice_slot(
                conn, change.automation_id
            )
        await append_report_delivery_route_audit_in_tx(
            conn,
            change=change,
            throttled=(change.admin_notify_claimed is False),
            pref_row=pref_row,
        )


def _new_chat_targets_in_routes(
    submitted_routes: Mapping[str, Any] | None,
    stored_routes: Mapping[str, Any] | None = None,
) -> set[str]:
    def _stored_chats(key: str) -> set[str]:
        if not isinstance(stored_routes, Mapping):
            return set()
        for stored_key, stored_targets in stored_routes.items():
            if isinstance(stored_key, str) and stored_key.strip() == key and isinstance(stored_targets, list):
                return {t.strip() for t in stored_targets if isinstance(t, str) and t.strip()}
        return set()

    chat_targets: set[str] = set()
    if isinstance(submitted_routes, Mapping):
        for route_key, route_targets in submitted_routes.items():
            if not isinstance(route_targets, list):
                continue
            already = _stored_chats(route_key.strip() if isinstance(route_key, str) else "")
            for item in route_targets:
                cleaned = item.strip() if isinstance(item, str) else ""
                if cleaned and is_dalton_chat_target(cleaned) and cleaned not in already:
                    chat_targets.add(cleaned)
    return chat_targets


class _FeishuGroupsUnavailableSentinel:
    """Marker indicating outside-lock Feishu group discovery failed (``FeishuGroupsUnavailable``)."""


FEISHU_GROUPS_UNAVAILABLE = _FeishuGroupsUnavailableSentinel()
_PrefetchReturnT = TypeVar("_PrefetchReturnT")


def _snapshot_routes_for_prefetch(
    stored_routes: Mapping[str, Any] | None,
) -> dict[str, list[str]]:
    if not isinstance(stored_routes, Mapping):
        return {}
    snap: dict[str, list[str]] = {}
    for raw_k, raw_v in stored_routes.items():
        if isinstance(raw_k, str) and raw_k.strip() and isinstance(raw_v, list):
            snap[raw_k.strip()] = _dedup_str_list(raw_v)
    return snap


class FeishuGroupsPrefetchRequired(Exception):
    """Raised inside the preference lock when a route adds a group target that
    was not prefetched outside the lock (or when locked routes changed again on redo)."""

    def __init__(self, locked_routes: Mapping[str, Any] | None) -> None:
        super().__init__("Feishu group prefetch required")
        self.locked_routes: dict[str, list[str]] = _snapshot_routes_for_prefetch(
            locked_routes
        )


async def prefetch_feishu_groups_for_route_patch(
    user_id: str | None,
    submitted_routes: Mapping[str, Any] | None,
    stored_routes: Mapping[str, Any] | None = None,
) -> list[dict[str, str]] | _FeishuGroupsUnavailableSentinel | None:
    """Fetch the Feishu group list before acquiring any DB lock only when
    ``submitted_routes`` adds a ``feishu:chat:`` target not already in ``stored_routes``.

    Never raises 503 outside the lock: when the bridge is down, returns
    ``FEISHU_GROUPS_UNAVAILABLE`` so the in-lock check raises 503 only after
    confirming a group target is genuinely newly added.
    """
    chat_targets = _new_chat_targets_in_routes(submitted_routes, stored_routes)
    if not chat_targets:
        return None

    from src.dalton.access_tiers import is_internal_or_admin

    if not await is_internal_or_admin(user_id):
        return []

    from src.dalton.notify.groups import (
        FeishuGroupsUnavailable,
        discover_feishu_notify_groups,
    )

    try:
        return await discover_feishu_notify_groups()
    except FeishuGroupsUnavailable:
        return FEISHU_GROUPS_UNAVAILABLE


_UUID_STR_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


async def _validate_report_automation_route_entries(
    user_id: str | None,
    submitted_routes: Mapping[str, Any] | None,
    stored_routes: Mapping[str, Any] | None,
    *,
    via_rest: bool,
    user_confirmed: bool,
) -> list[tuple[Any, dict[str, Any]]]:
    """Enforce ``validate_report_profile_change`` for ``automation:<uuid>`` report-task routes."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid or not isinstance(submitted_routes, Mapping):
        return []

    changed_entries: list[tuple[str, list[str]]] = []
    for raw_k, raw_v in submitted_routes.items():
        if not isinstance(raw_k, str):
            continue
        rk = raw_k.strip()
        if not rk.startswith("automation:"):
            continue
        aid = rk[len("automation:") :].strip()
        if not _UUID_STR_RE.fullmatch(aid):
            continue
        if not isinstance(raw_v, list) or not raw_v:
            continue
        new_targets = _dedup_str_list(raw_v)
        if not new_targets:
            continue
        old_raw = stored_routes.get(rk) if isinstance(stored_routes, Mapping) else None
        old_targets = _dedup_str_list(old_raw) if isinstance(old_raw, list) else []
        if new_targets == old_targets:
            continue
        changed_entries.append((aid, new_targets, old_targets))

    if not changed_entries:
        return []

    from fastapi import HTTPException
    from src.dalton.database.automation_reports import (
        automation_has_validated_report_profile,
        parse_report_profile,
    )
    from src.dalton.report_skills import ReportProfilesUnavailable
    from src.dalton.services.report_delivery import (
        ReportDeliveryError,
        instruction_uses_report_skill,
        resolve_report_profile_id,
        validate_report_profile_change,
    )
    from src.server.database import automation as auto_db

    from src.dalton.notify.delivery_mutex import check_route_held_delivery_conflict

    validated_changes: list[tuple[Any, dict[str, Any]]] = []
    for aid, targets, old_targets in changed_entries:
        auto = await auto_db.get_automation(aid, cleaned_uid)
        if not auto:
            continue
        delivery_conflict = check_route_held_delivery_conflict(auto, targets)
        if delivery_conflict:
            raise HTTPException(status_code=409, detail=delivery_conflict)
        meta = auto.get("metadata") if isinstance(auto.get("metadata"), Mapping) else {}
        try:
            if not (
                automation_has_validated_report_profile(auto)
                or instruction_uses_report_skill(auto.get("instruction"))
            ):
                continue
            existing_parsed, _ = parse_report_profile(meta)
            if existing_parsed:
                profile_id = str(existing_parsed["profile"])
            else:
                profile_id = resolve_report_profile_id(
                    auto.get("instruction"),
                    metadata=meta,
                    name=auto.get("name"),
                )
        except ReportProfilesUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail=f"技能 {exc.skill} 的报告类型列表暂时读取失败，请稍后重试。",
            ) from None
        except ReportDeliveryError as exc:
            status = 503 if exc.code == "profiles_unavailable" else 400
            raise HTTPException(status_code=status, detail=exc.message) from None

        feishu_targets = [t for t in targets if t.startswith("feishu:")]
        discord_dms = [t for t in targets if t.startswith("discord:user:")]
        discord_channels = [t for t in targets if t.startswith("discord:channel:")]
        other_targets = [
            t for t in targets if not t.startswith(("feishu:", "discord:"))
        ]

        candidate_profile: dict[str, Any] = {
            "profile": profile_id,
            "report_targets": feishu_targets,
            "failure_targets": discord_dms,
        }
        if discord_channels or other_targets or not feishu_targets:
            candidate_profile["text_targets"] = (
                discord_channels + discord_dms + other_targets
            )

        prev_route_groups = [
            t for t in old_targets if _is_group_or_channel_target(t)
        ]
        prev_route_weixin_dms = [
            t for t in old_targets if is_dalton_weixin_user_target(t)
        ]

        try:
            change = await validate_report_profile_change(
                cleaned_uid,
                auto,
                candidate_profile,
                via_rest=via_rest,
                confirmed=bool(user_confirmed),
                action="route_update",
                previous_groups_override=prev_route_groups if old_targets else None,
                previous_dm_targets_override=prev_route_weixin_dms if old_targets else None,
                skip_skill_match=True,
            )
        except ReportDeliveryError as exc:
            status = 403 if exc.code in {
                "forbidden",
                "rest_group_target_forbidden",
                "unauthorized_group",
                "not_group_member",
                "admin_only_channel",
                "workspace_forbidden",
                "dm_not_bound",
                "feishu_not_bound",
                "owner_tier_forbidden",
            } else 503 if exc.code == "profiles_unavailable" else 400
            raise HTTPException(status_code=status, detail=exc.message) from None
        validated_changes.append((change, dict(auto)))
    return validated_changes


async def _assert_no_route_held_delivery_conflicts_in_tx(
    user_id: str | None,
    submitted_routes: Mapping[str, Any] | None,
    stored_routes: Mapping[str, Any] | None,
    *,
    conn: Any,
) -> None:
    """Re-verify ``automation:<uuid>`` route vs ``delivery_config.methods`` inside the preference lock tx.

    Acquires ``FOR SHARE`` on matching ``automations`` rows in deterministic ID order
    after ``lock_user_preferences``, matching the lock order used by automation updates
    and recycle-bin restore.
    """
    from fastapi import HTTPException
    from psycopg.rows import dict_row

    from src.dalton.capabilities import CapabilityId, has_capability
    from src.dalton.notify.delivery_mutex import check_route_held_delivery_conflict

    if not has_capability(CapabilityId.CHANNEL_GATEWAY):
        return
    cleaned_uid = str(user_id or "").strip()
    if (
        not cleaned_uid
        or not isinstance(submitted_routes, Mapping)
        or conn is None
        or not hasattr(conn, "cursor")
    ):
        return

    targets_by_aid: dict[str, list[str]] = {}
    for raw_k, raw_v in submitted_routes.items():
        if not isinstance(raw_k, str):
            continue
        rk = raw_k.strip()
        if not rk.startswith("automation:"):
            continue
        aid = rk[len("automation:") :].strip()
        if not _UUID_STR_RE.fullmatch(aid):
            continue
        if not isinstance(raw_v, list) or not raw_v:
            continue
        new_targets = _dedup_str_list(raw_v)
        if not new_targets:
            continue
        old_raw = stored_routes.get(rk) if isinstance(stored_routes, Mapping) else None
        old_targets = _dedup_str_list(old_raw) if isinstance(old_raw, list) else []
        if new_targets == old_targets:
            continue
        targets_by_aid[aid.lower()] = new_targets

    if not targets_by_aid:
        return

    sorted_aids = sorted(targets_by_aid)
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT automation_id::text AS automation_id, delivery_config
            FROM automations
            WHERE automation_id = ANY(%s::uuid[])
              AND user_id = %s
              AND deleted_at IS NULL
            ORDER BY automation_id ASC
            FOR SHARE
            """,
            (sorted_aids, cleaned_uid),
        )
        rows = await cur.fetchall()

    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        aid = str(row.get("automation_id") or "").strip().lower()
        targets = targets_by_aid.get(aid)
        if not targets:
            continue
        conflict = check_route_held_delivery_conflict(row, targets)
        if conflict:
            raise HTTPException(status_code=409, detail=conflict)


async def validate_dalton_notify_routes_for_user(
    user_id: str | None,
    submitted_routes: Mapping[str, Any] | None,
    stored_routes: Mapping[str, Any] | None = None,
    *,
    discovered_groups: Iterable[Mapping[str, Any]]
    | _FeishuGroupsUnavailableSentinel
    | None = None,
    expected_stored_routes: Mapping[str, list[str]] | None = None,
    via_rest: bool = False,
    conn: Any = None,
) -> None:
    """Enforce the group-target rules inside the preference lock without making
    any network call.

    Never calls ``discover_feishu_notify_groups``: if a newly added group target
    is discovered inside the lock while ``discovered_groups is None`` (or if
    ``expected_stored_routes`` on the redo no longer matches ``stored_routes``),
    raises ``FeishuGroupsPrefetchRequired`` so the caller rolls back the
    transaction, releases the lock, prefetches outside the lock, and retries once.
    """
    from fastapi import HTTPException

    if (
        expected_stored_routes is not None
        and _snapshot_routes_for_prefetch(stored_routes) != dict(expected_stored_routes)
    ):
        raise FeishuGroupsPrefetchRequired(stored_routes)

    await _assert_no_route_held_delivery_conflicts_in_tx(
        user_id,
        submitted_routes,
        stored_routes,
        conn=conn,
    )

    if via_rest:
        await _enforce_rest_group_target_restriction(
            user_id, submitted_routes, stored_routes
        )

    chat_targets = _new_chat_targets_in_routes(submitted_routes, stored_routes)
    if not chat_targets:
        return

    from src.dalton.access_tiers import is_internal_or_admin

    if not await is_internal_or_admin(user_id):
        raise HTTPException(
            status_code=403,
            detail="外部成员不能使用飞书群推送",
        )
    if discovered_groups is None:
        raise FeishuGroupsPrefetchRequired(stored_routes)
    if isinstance(discovered_groups, _FeishuGroupsUnavailableSentinel):
        raise HTTPException(
            status_code=503,
            detail="飞书群列表暂时不可用，请稍后再试",
        )
    groups = list(discovered_groups)
    known = {f"feishu:chat:{g['chat_id']}" for g in groups}
    unknown = sorted(chat_targets - known)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail=f"群 {unknown[0]} 不在机器人已加入的群列表中（请先把机器人拉进群，再刷新群列表）",
        )


async def run_with_feishu_group_prefetch(
    *,
    user_id: str | None,
    submitted_routes: Mapping[str, Any] | None,
    read_unlocked_routes: Callable[[], Awaitable[Mapping[str, Any] | None]],
    run_in_lock: Callable[
        [
            list[dict[str, str]] | _FeishuGroupsUnavailableSentinel | None,
            dict[str, list[str]] | None,
        ],
        Awaitable[_PrefetchReturnT],
    ],
    via_rest: bool = False,
    user_confirmed: bool = False,
    skip_report_profile_validation: bool = False,
) -> _PrefetchReturnT:
    """Shared 'outside-lock prefetch -> in-lock validation -> at most one redo' helper
    used by ``toggle_system_job``, ``PUT /api/v1/users/me/preferences``, and
    ``apply_dalton_notify_preference_patch``."""
    from src.dalton.settings import is_dalton_enabled

    dalton_on = is_dalton_enabled()
    unlocked_routes = (
        await read_unlocked_routes()
        if (
            _new_chat_targets_in_routes(submitted_routes, None)
            or (
                dalton_on
                and via_rest
                and _rest_group_targets_in_changed_routes(submitted_routes, None)
            )
            or (
                dalton_on
                and not skip_report_profile_validation
                and isinstance(submitted_routes, Mapping)
                and any(
                    isinstance(k, str) and k.strip().startswith("automation:")
                    for k in submitted_routes
                )
            )
        )
        else None
    )
    if via_rest and dalton_on:
        await _enforce_rest_group_target_restriction(
            user_id, submitted_routes, unlocked_routes
        )
    report_changes: list[tuple[Any, dict[str, Any]]] = []
    if dalton_on and not skip_report_profile_validation:
        report_changes = await _validate_report_automation_route_entries(
            user_id,
            submitted_routes,
            unlocked_routes,
            via_rest=via_rest,
            user_confirmed=user_confirmed,
        )
    prefetched = await prefetch_feishu_groups_for_route_patch(
        user_id,
        submitted_routes,
        unlocked_routes,
    )
    tok = _PENDING_ROUTE_CHANGES_VAR.set(report_changes)
    try:
        try:
            res = await run_in_lock(prefetched, None)
            for change, auto in report_changes:
                await change.finalize(automation=auto)
            return res
        except FeishuGroupsPrefetchRequired as first_exc:
            if via_rest and dalton_on:
                await _enforce_rest_group_target_restriction(
                    user_id, submitted_routes, first_exc.locked_routes
                )
            if dalton_on and not skip_report_profile_validation:
                report_changes = await _validate_report_automation_route_entries(
                    user_id,
                    submitted_routes,
                    first_exc.locked_routes,
                    via_rest=via_rest,
                    user_confirmed=user_confirmed,
                )
            _PENDING_ROUTE_CHANGES_VAR.set(report_changes)
            retry_prefetched = await prefetch_feishu_groups_for_route_patch(
                user_id,
                submitted_routes,
                first_exc.locked_routes,
            )
            try:
                res = await run_in_lock(retry_prefetched, first_exc.locked_routes)
                for change, auto in report_changes:
                    await change.finalize(automation=auto)
                return res
            except FeishuGroupsPrefetchRequired as second_exc:
                from fastapi import HTTPException

                raise HTTPException(
                    status_code=409,
                    detail="配置刚被其他人修改，请重试",
                ) from second_exc
    finally:
        _PENDING_ROUTE_CHANGES_VAR.reset(tok)


def reject_direct_data_task_route_edits(
    model_pref: Mapping[str, Any] | None,
    submitted_routes: Any,
    stored_routes: Any = None,
) -> None:
    """Reject any direct addition, modification, or deletion of ``data:*`` keys via user preferences API.

    Unchanged pass-through ``data:*`` entries (identical to ``stored_routes``) are permitted
    so callers submitting a full ``dalton_notify_routes`` bag while editing non-``data:*`` keys
    are not blocked.
    """
    if not isinstance(model_pref, Mapping):
        return
    from fastapi import HTTPException

    detail_msg = (
        "公司公共数据任务的推送路由请通过系统任务接口 "
        "POST /api/v1/dalton/system-jobs/data:<job_key> 修改"
    )
    stored_data_routes: dict[str, list[str]] = {}
    if isinstance(stored_routes, Mapping):
        for sk, sv in stored_routes.items():
            if isinstance(sk, str) and sk.strip().lower().startswith("data:") and isinstance(sv, list):
                stored_data_routes[sk.strip()] = _dedup_str_list(sv)

    if DALTON_NOTIFY_ROUTES_KEY in model_pref and submitted_routes is None:
        if stored_data_routes:
            raise HTTPException(status_code=400, detail=detail_msg)
        return

    if not isinstance(submitted_routes, Mapping):
        return

    for raw_k, raw_v in submitted_routes.items():
        if not isinstance(raw_k, str):
            continue
        cleaned_k = raw_k.strip()
        if not cleaned_k.lower().startswith("data:"):
            continue
        if raw_v is None or not isinstance(raw_v, list):
            raise HTTPException(status_code=400, detail=detail_msg)
        if any(not isinstance(item, str) or not item.strip() for item in raw_v):
            raise HTTPException(status_code=400, detail=detail_msg)
        norm_sub = _dedup_str_list(raw_v)
        if cleaned_k not in stored_data_routes or norm_sub != stored_data_routes[cleaned_k]:
            raise HTTPException(status_code=400, detail=detail_msg)


def collect_auto_pruned_data_task_routes(
    user_id: str | None,
    post_validation_routes: Any,
    stored_routes: Any = None,
) -> dict[str, tuple[list[str], list[str]]]:
    """Return ``{route_key: (old_targets, new_targets)}`` for ``data:*`` routes auto-pruned for the primary admin."""
    from src.dalton.access_tiers import get_primary_admin_user_id_sync

    uid = str(user_id or "").strip()
    primary_admin = get_primary_admin_user_id_sync()
    if not uid or not primary_admin or uid != primary_admin:
        return {}
    if not isinstance(post_validation_routes, Mapping) or not isinstance(stored_routes, Mapping):
        return {}

    stored_data_routes: dict[str, list[str]] = {}
    for sk, sv in stored_routes.items():
        if isinstance(sk, str) and sk.strip().lower().startswith("data:") and isinstance(sv, list):
            stored_data_routes[sk.strip()] = _dedup_str_list(sv)

    pruned: dict[str, tuple[list[str], list[str]]] = {}
    for rk, rv in post_validation_routes.items():
        if not isinstance(rk, str) or not isinstance(rv, list):
            continue
        cleaned_rk = rk.strip()
        if not cleaned_rk.lower().startswith("data:"):
            continue
        old_targets = stored_data_routes.get(cleaned_rk)
        new_targets = _dedup_str_list(rv)
        if old_targets is not None and new_targets != old_targets:
            pruned[cleaned_rk] = (old_targets, new_targets)
    return pruned


async def apply_dalton_notify_preference_patch(
    user_id: str,
    model_pref_patch: dict[str, Any],
    *,
    conn: Any = None,
    user_confirmed: bool = False,
    skip_report_profile_validation: bool = False,
) -> dict[str, Any]:
    """Validate and persist a ``model_preference`` patch using the exact same
    validation pipeline as ``PUT /api/v1/users/me/preferences``."""
    from src.server.database.pool import get_db_connection
    from src.server.database.user import (
        invalidate_user_prefs_cache,
        invalidate_user_profile_cache,
        lock_user_preferences,
        upsert_user_preferences,
    )

    raw_patch_routes = model_pref_patch.get(DALTON_NOTIFY_ROUTES_KEY)
    non_data_submitted_routes = (
        {
            k: v
            for k, v in raw_patch_routes.items()
            if isinstance(k, str) and not k.strip().lower().startswith("data:")
        }
        if isinstance(raw_patch_routes, Mapping)
        else None
    )

    async def _read_unlocked_routes() -> Mapping[str, Any] | None:
        unlocked = await get_user_preferences(user_id)
        unlocked_mp = (
            (unlocked or {}).get("model_preference")
            if isinstance(unlocked, Mapping)
            else None
        )
        routes = (
            unlocked_mp.get(DALTON_NOTIFY_ROUTES_KEY)
            if isinstance(unlocked_mp, Mapping)
            else None
        )
        return routes if isinstance(routes, Mapping) else None

    async def _execute_locked_patch(
        db_conn: Any,
        prefetched_groups: list[dict[str, str]]
        | _FeishuGroupsUnavailableSentinel
        | None,
        expected_stored_routes: dict[str, list[str]] | None,
    ) -> dict[str, Any]:
        locked = await lock_user_preferences(user_id, conn=db_conn)
        stored_model_pref = dict((locked or {}).get("model_preference") or {})
        model_pref = copy.deepcopy(model_pref_patch)
        effective = {
            **stored_model_pref,
            **{k: v for k, v in model_pref.items() if v is not None},
        }
        raw_submitted_routes = model_pref.get(DALTON_NOTIFY_ROUTES_KEY)
        submitted_routes = (
            dict(raw_submitted_routes)
            if isinstance(raw_submitted_routes, Mapping)
            else raw_submitted_routes
        )
        stored_routes = stored_model_pref.get(DALTON_NOTIFY_ROUTES_KEY)
        reject_direct_data_task_route_edits(
            model_pref, submitted_routes, stored_routes
        )

        def _patch_contains_weixin_target(mp: Mapping[str, Any]) -> bool:
            raw_targets = mp.get(DALTON_NOTIFY_TARGETS_KEY)
            if isinstance(raw_targets, list) and any(
                isinstance(t, str) and is_dalton_weixin_user_target(t)
                for t in raw_targets
            ):
                return True
            raw_routes = mp.get(DALTON_NOTIFY_ROUTES_KEY)
            if isinstance(raw_routes, Mapping):
                for rlist in raw_routes.values():
                    if isinstance(rlist, list) and any(
                        isinstance(t, str) and is_dalton_weixin_user_target(t)
                        for t in rlist
                    ):
                        return True
            return False

        needs_bound_dm = (
            (not skip_report_profile_validation)
            and (
                DALTON_NOTIFY_ROUTES_KEY in model_pref
                or DALTON_NOTIFY_TARGETS_KEY in model_pref
            )
        ) or _patch_contains_weixin_target(model_pref)
        bound_dm_targets = (
            await load_bound_dm_targets(user_id, conn=db_conn)
            if needs_bound_dm
            else None
        )
        validate_dalton_model_preferences(
            model_pref,
            effective_model_preference=effective,
            stored_model_preference=stored_model_pref,
            bound_dm_targets=bound_dm_targets,
            skip_task_dm_list_check=skip_report_profile_validation,
        )
        pruned_data_task_routes = collect_auto_pruned_data_task_routes(
            user_id,
            model_pref.get(DALTON_NOTIFY_ROUTES_KEY),
            stored_routes,
        )
        if not skip_report_profile_validation:
            await validate_dalton_notify_routes_for_user(
                user_id,
                submitted_routes,
                stored_routes,
                discovered_groups=prefetched_groups,
                expected_stored_routes=expected_stored_routes,
                conn=db_conn,
            )

        updated_row = await upsert_user_preferences(
            user_id=user_id,
            model_preference=model_pref,
            conn=db_conn,
        )
        await record_pending_report_route_changes_in_tx(db_conn, pref_row=updated_row)
        if pruned_data_task_routes:
            from src.dalton.autonomy.system_jobs import (
                record_auto_pruned_data_task_routes,
            )

            await record_auto_pruned_data_task_routes(
                db_conn,
                actor_user_id=str(user_id).strip(),
                pruned_routes=pruned_data_task_routes,
            )
        return updated_row

    if conn is not None:
        async with conn.transaction():
            return await _execute_locked_patch(conn, None, None)

    async def _run_in_lock(
        prefetched_groups: list[dict[str, str]]
        | _FeishuGroupsUnavailableSentinel
        | None,
        expected_stored_routes: dict[str, list[str]] | None,
    ) -> dict[str, Any]:
        async with get_db_connection() as owned_conn, owned_conn.transaction():
            return await _execute_locked_patch(
                owned_conn, prefetched_groups, expected_stored_routes
            )

    updated = await run_with_feishu_group_prefetch(
        user_id=user_id,
        submitted_routes=non_data_submitted_routes,
        read_unlocked_routes=_read_unlocked_routes,
        run_in_lock=_run_in_lock,
        via_rest=False,
        user_confirmed=user_confirmed,
        skip_report_profile_validation=skip_report_profile_validation,
    )
    await invalidate_user_prefs_cache(user_id)
    await invalidate_user_profile_cache(user_id)
    return updated


async def add_dalton_personal_notify_target(
    user_id: str,
    target: str,
    label: str | None = None,
) -> dict[str, Any]:
    """Re-read, append-dedup, validate, and write a personal notify target under
    ``lock_user_preferences`` in a single transaction."""
    cleaned_target = str(target or "").strip()
    cleaned_label = (
        normalize_dalton_notify_label(label)
        if isinstance(label, str) and label.strip()
        else ""
    )

    def _append(existing: list[str]) -> list[str]:
        return existing if cleaned_target in existing else [*existing, cleaned_target]

    return await _update_dalton_personal_notify_targets(
        user_id,
        _append,
        labels_patch={cleaned_target: cleaned_label} if cleaned_label else None,
        weixin_target=cleaned_target,
    )


async def remove_dalton_personal_notify_target(
    user_id: str,
    target: str,
) -> dict[str, Any]:
    """Re-read the stored personal targets under ``lock_user_preferences``, drop
    ``target``, validate (which also cleans its stale route and label refs), and
    write in the same transaction."""
    cleaned_target = str(target or "").strip()
    return await _update_dalton_personal_notify_targets(
        user_id,
        lambda existing: [t for t in existing if t != cleaned_target],
    )


async def _update_dalton_personal_notify_targets(
    user_id: str,
    edit_targets: Callable[[list[str]], list[str]],
    *,
    labels_patch: dict[str, str] | None = None,
    weixin_target: str = "",
) -> dict[str, Any]:
    """Compute the next personal target list from the locked stored one, then
    validate and write it inside that same transaction."""
    from src.server.database.pool import get_db_connection
    from src.server.database.user import (
        invalidate_user_prefs_cache,
        invalidate_user_profile_cache,
        lock_user_preferences,
        upsert_user_preferences,
    )

    async with get_db_connection() as conn, conn.transaction():
        locked = await lock_user_preferences(user_id, conn=conn)
        stored_model_pref = dict((locked or {}).get("model_preference") or {})
        stored_other_pref = dict((locked or {}).get("other_preference") or {})

        raw_existing = (
            stored_model_pref.get(DALTON_NOTIFY_TARGETS_KEY)
            if DALTON_NOTIFY_TARGETS_KEY in stored_model_pref
            else stored_other_pref.get(DALTON_NOTIFY_TARGETS_KEY)
        )
        existing_targets = _normalize_stored_value(
            DALTON_NOTIFY_TARGETS_KEY, raw_existing
        )
        next_targets = edit_targets(
            list(existing_targets) if isinstance(existing_targets, list) else []
        )

        model_pref: dict[str, Any] = {
            DALTON_NOTIFY_TARGETS_KEY: next_targets,
        }
        if labels_patch:
            model_pref[DALTON_NOTIFY_TARGET_LABELS_KEY] = dict(labels_patch)

        effective = {
            **stored_model_pref,
            **{k: v for k, v in model_pref.items() if v is not None},
        }
        submitted_routes = model_pref.get(DALTON_NOTIFY_ROUTES_KEY)
        stored_routes = stored_model_pref.get(DALTON_NOTIFY_ROUTES_KEY)

        bound_dm_targets = (
            await load_bound_dm_targets(user_id, conn=conn)
            if is_dalton_weixin_user_target(weixin_target)
            else None
        )
        validate_dalton_model_preferences(
            model_pref,
            effective_model_preference=effective,
            stored_model_preference=stored_model_pref,
            bound_dm_targets=bound_dm_targets,
        )
        pruned_data_task_routes = collect_auto_pruned_data_task_routes(
            user_id,
            model_pref.get(DALTON_NOTIFY_ROUTES_KEY),
            stored_routes,
        )
        await validate_dalton_notify_routes_for_user(
            user_id,
            submitted_routes,
            stored_routes,
        )

        updated = await upsert_user_preferences(
            user_id=user_id,
            model_preference=model_pref,
            conn=conn,
        )
        if pruned_data_task_routes:
            from src.dalton.autonomy.system_jobs import (
                record_auto_pruned_data_task_routes,
            )

            await record_auto_pruned_data_task_routes(
                conn,
                actor_user_id=str(user_id).strip(),
                pruned_routes=pruned_data_task_routes,
            )

    await invalidate_user_prefs_cache(user_id)
    await invalidate_user_profile_cache(user_id)
    return updated

