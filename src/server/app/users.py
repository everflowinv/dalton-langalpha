"""User Management API Router — user profile and preferences endpoints."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import File, UploadFile
from pydantic import BaseModel
from src.llms.preferences import (
    MOVED_MODEL_KEYS,
    PROFILE_FIELDS,
    TuningError,
    validate_tuning,
)
from src.utils.storage import get_public_url, upload_bytes

from src.server.auth.jwt_bearer import get_current_auth_info, AuthInfo
from src.server.database.onboarding_progress import (
    get_onboarding_progress,
    patch_onboarding_progress,
)
from src.server.database.pool import get_db_connection
from src.server.dependencies.principal import CurrentPrincipal, ReadUserId
from src.server.database.user import (
    PreferenceChanged,
    create_user as db_create_user,
    create_user_from_auth,
    delete_user_preferences as db_delete_user_preferences,
    find_user_by_email,
    get_user as db_get_user,
    get_user_preferences as db_get_user_preferences,
    lock_user_preferences as db_lock_user_preferences,
    get_user_with_preferences,
    invalidate_user_prefs_cache,
    invalidate_user_profile_cache,
    migrate_user_id,
    update_user as db_update_user,
    upsert_user_preferences,
)
from src.server.services.llm.config import BACKGROUND_FOLLOWS
from src.server.services.llm.custom_catalog import (
    refuse_custom_model_endpoints,
    validate_custom_models,
    validate_custom_providers,
)
from src.server.services.llm.payers import ModelPayer, model_payers
from src.server.services.llm.thread_model import (
    DEFAULT_MODEL_KEYS,
    DEFAULT_MODEL_SCOPES,
    carry_default_change,
)
from src.server.services.llm.user_models import model_preference_of
from src.server.services.claude_code.plan import credits_unknown
from src.server.services.features import granted_override_keys
from src.server.services.onboarding import maybe_complete_onboarding
from src.server.models.onboarding import (
    ACCOUNT_SETUP_KEY,
    OnboardingProgressPatch,
    OnboardingProgressResponse,
)
from src.server.models.profile_vocabulary import STRUCTURED_PREFERENCES, check_profile
from src.server.models.user import (
    OrganizationResponse,
    PolicyResponse,
    UserBase,
    UserPreferencesResponse,
    UserPreferencesUpdate,
    UserPreferencesUpdateResponse,
    UserResponse,
    UserUpdate,
    UserWithPreferencesResponse,
)
from src.server.utils.api import (
    AnyStateServiceUserId,
    AnyStateUserId,
    CurrentUserId,
    handle_api_exceptions,
    raise_not_found,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["Users"])


# ==================== Auth Sync ====================


class AuthSyncRequest(BaseModel):
    email: Optional[str] = None
    name: Optional[str] = None
    avatar_url: Optional[str] = None
    timezone: Optional[str] = None
    locale: Optional[str] = None


class AuthPrincipalResponse(BaseModel):
    user_id: str
    auth: Literal["session", "service", "oauth", "pat", "computer"]
    client_id: Optional[str] = None
    scopes: list[str]
    # The computer a computer's token belongs to.
    computer_id: Optional[str] = None


@router.get("/auth/principal", response_model=AuthPrincipalResponse)
async def get_auth_principal(principal: CurrentPrincipal):
    """Who is calling and, for a token, what it may do. Every token reaches
    it, whatever its scopes, so a client can show who it signed in as."""
    return AuthPrincipalResponse(
        user_id=principal.user_id,
        auth=principal.auth,
        client_id=principal.client_id,
        scopes=list(principal.scopes),
        computer_id=principal.computer_id,
    )


class CliAuthResponse(BaseModel):
    # False on a server that asks no credential (oss mode).
    auth_required: bool
    # Where `la login` signs in, the issuer's discovery document beside it;
    # null when this server takes no sign-in from the CLI.
    issuer: Optional[str] = None
    client_id: Optional[str] = None
    # What `la login` asks the issuer for besides who the user is: the API
    # scopes where this server reads them from the token itself, none where
    # the platform grants them from the user's consent and plan.
    scopes: list[str]
    personal_access_tokens: bool


@router.get("/auth/cli", response_model=CliAuthResponse)
async def get_cli_auth():
    """How the ``la`` CLI signs in to this server. Public: the CLI asks before
    it holds any credential."""
    from src.config.env import PLATFORM_SERVICE_URL, OAUTH_CLI_CLIENT_ID, OAUTH_RESOURCE_ISSUER
    from src.config.settings import HOST_MODE
    from src.server.auth.oauth_resource import oauth_resource_enabled
    from src.server.services.cli_tokens import SCOPES

    from src.dalton.auth.dispatch import is_cli_auth_required  # DALTON-HOOK(standalone-core): report auth_required=True in local auth mode

    signs_in = oauth_resource_enabled() and bool(OAUTH_CLI_CLIENT_ID)
    return CliAuthResponse(
        auth_required=is_cli_auth_required(host_mode=HOST_MODE),  # DALTON-HOOK(standalone-core): local mode requires authentication even under HOST_MODE=oss
        issuer=OAUTH_RESOURCE_ISSUER if signs_in else None,
        client_id=OAUTH_CLI_CLIENT_ID if signs_in else None,
        scopes=[] if PLATFORM_SERVICE_URL else list(SCOPES),
        personal_access_tokens=bool(PLATFORM_SERVICE_URL),
    )


@router.post("/auth/sync", response_model=UserWithPreferencesResponse)
@handle_api_exceptions("sync user", logger)
async def sync_user(
    body: AuthSyncRequest,
    auth_info: AuthInfo = Depends(get_current_auth_info),
):
    """
    Sync Supabase user to backend after OAuth/email login.

    Three cases: existing UUID match (backfill auth_provider/timezone), legacy
    email match (migrate PK to UUID), or new user (create with auth_provider).
    ``locale`` is never backfilled here — NULL means "no explicit preference".
    """
    user_id = auth_info.user_id
    auth_provider = auth_info.auth_provider
    # DALTON-HOOK(dalton-auth): validate token email and disable legacy email migration in Dalton mode
    from src.dalton.auth import resolve_dalton_sync_email

    sync_email, allow_legacy_migration = resolve_dalton_sync_email(auth_info, body.email)

    # DALTON-HOOK(member-removal): serialize /auth/sync writes against Phase 1 removal under account_advisory_lock_key and re-check ledger inside the write tx
    from src.dalton.services.member_removal_state import (
        require_member_sync_not_revoked,
        serialized_auth_sync_tx,
    )

    async with serialized_auth_sync_tx(user_id=user_id, email=sync_email) as sync_conn:
        conn_kw = {"conn": sync_conn} if sync_conn is not None else {}

        # 1. Already exists by UUID?
        existing = await db_get_user(user_id, **conn_kw)
        if existing:
            # DALTON-HOOK(member-removal): check persisted email inside account-locked tx when /auth/sync omitted email
            if not sync_email and existing.get("email"):
                await require_member_sync_not_revoked(email=existing.get("email"), **conn_kw)
            updates = {}

            # Lazy-backfill NULL fields. Deliberately skip `locale` — that column
            # encodes the user's explicit Settings preference. A NULL row means
            # "no preference; use browser locale via the frontend detector".
            if auth_provider and not existing.get("auth_provider"):
                updates["auth_provider"] = auth_provider
            if body.timezone and not existing.get("timezone"):
                updates["timezone"] = body.timezone

            # Throttle last_login_at writes — only update if stale (>1 hour)
            last_login = existing.get("last_login_at")
            now = datetime.now(tz=last_login.tzinfo if last_login else None)
            if not last_login or (now - last_login).total_seconds() > 3600:
                updates["last_login_at"] = now

            if updates:
                await db_update_user(user_id=user_id, **updates, **conn_kw)

            # DALTON-HOOK(dalton-auth): idempotently seed missing dalton_user_roles on existing-user /auth/sync
            from src.dalton.auth.roles import maybe_seed_user_role_on_login

            await maybe_seed_user_role_on_login(
                user_id=user_id,
                email=sync_email or existing.get("email"),
                **conn_kw,
            )
            synced_branch = "existing"
        elif allow_legacy_migration and sync_email:
            # 2. Legacy email-based user?
            # DALTON-HOOK(dalton-auth): legacy email migration disabled in Dalton mode; new user uses token email
            legacy = await find_user_by_email(sync_email)
            if legacy and await migrate_user_id(legacy["user_id"], user_id):
                logger.info(f"Migrated legacy user {legacy['user_id']} -> {user_id}")
                synced_branch = "migrated"
            else:
                await create_user_from_auth(
                    user_id=user_id,
                    email=sync_email,
                    name=body.name,
                    avatar_url=body.avatar_url,
                    auth_provider=auth_provider,
                    timezone=body.timezone,
                    locale=None,
                    **conn_kw,
                )
                synced_branch = "created"
        else:
            # 3. Brand-new user. `locale` is left NULL — only set when the user
            # explicitly picks a language in Settings. The frontend detector handles
            # browser-locale and English-fallback at render time.
            await create_user_from_auth(
                user_id=user_id,
                email=sync_email,
                name=body.name,
                avatar_url=body.avatar_url,
                auth_provider=auth_provider,
                timezone=body.timezone,
                locale=None,
                **conn_kw,
            )
            synced_branch = "created"

    # DALTON-HOOK(user-defaults): return the seeded preferences row (the
    # hand-off default) instead of None, so the client's first sync does not
    # cache "no preferences" over it.
    _ = synced_branch
    result = await get_user_with_preferences(user_id)
    if not result:
        raise_not_found("User")
    user_resp = UserResponse.model_validate(result["user"])
    pref_resp = None
    if result.get("preferences"):
        pref_resp = UserPreferencesResponse.model_validate(result["preferences"])
    return UserWithPreferencesResponse(user=user_resp, preferences=pref_resp)


# ==================== User CRUD ====================


@router.post("/users", response_model=UserResponse, status_code=201)
@handle_api_exceptions("create user", logger, conflict_on_value_error=True)
async def create_user(
    request: UserBase,
    user_id: CurrentUserId,
):
    """Create a new user. Raises 409 if user_id already exists."""
    # DALTON-HOOK(dalton-auth): ignore body email on POST /users when Dalton auth is enabled; use verified token email
    from src.dalton.auth import resolve_dalton_create_user_email

    effective_email = resolve_dalton_create_user_email(user_id, request.email)

    user = await db_create_user(
        user_id=user_id,
        email=effective_email,
        name=request.name,
        avatar_url=request.avatar_url,
        timezone=request.timezone,
        locale=request.locale,
    )

    logger.info(f"Created user {user_id}")
    return UserResponse.model_validate(user)


@router.get("/users/me", response_model=UserWithPreferencesResponse)
@handle_api_exceptions("get user", logger)
async def get_current_user(
    user_id: AnyStateUserId,
    refresh_tier: bool = Query(False, description="Bust cached platform tier (use after invitation redemption)"),
):
    """Get current user profile and preferences.

    Set ``refresh_tier=true`` to bust the cached platform tier (e.g. after
    invitation redemption). Access tier and plan display name are cached 5 min.
    While the platform is unreachable they are its last answer, and 503 when
    it has given none, unless the account is known to be suspended, which is
    answered with no access. A suspended account still gets its answer, which
    is how a client learns it is suspended (``organization.suspended``).
    """
    result = await get_user_with_preferences(user_id)

    if not result:
        raise_not_found("User")

    user_response = UserResponse.model_validate(result["user"])

    # Populate platform membership: access tier + plan display name.
    # Both fields share a single Redis cache entry (5 min TTL) so this never
    # costs more than one platform-service round-trip per user per 5 minutes.
    from src.server.services.platform_client import quota_service_unavailable
    from src.server.services.membership import read_membership, plan_unknown
    membership = await read_membership(user_id, refresh=refresh_tier)
    # Read after the membership, so a refresh above is what it sees.
    from src.server.services.account import read_standing

    standing = await read_standing(user_id)
    if plan_unknown(membership):
        # A tier written here is one the web acts on, so with nothing on
        # record a 503 leaves a client on what it already holds. A suspended
        # account is answered all the same, with no access (-1): the web's
        # setup gate then asks the routes the suspension refuses, and sends
        # no one to setup on a refused read.
        if not standing.suspended:
            raise quota_service_unavailable()
    else:
        user_response.access_tier = int(membership.get("access_tier", -1))
        user_response.plan_display_name = membership.get("plan_display_name")
    account = standing.account
    if account is not None and account.org is not None:
        user_response.organization = OrganizationResponse(
            id=account.org.id, name=account.org.name, suspended=account.org.suspended,
            teams=[{"id": t.id, "name": t.name, "role": t.role} for t in account.teams],
        )
    elif standing.suspended:
        # Only the hint is known: the organization is not, its suspension is.
        user_response.organization = OrganizationResponse(suspended=True)
    if standing.policy is not None:
        user_response.policy = PolicyResponse.model_validate(standing.policy.for_client())
    from src.server.services.llm.config import deployment_serves_default

    user_response.deployment_serves = deployment_serves_default()

    preferences_response = None
    if result["preferences"]:
        preferences_response = UserPreferencesResponse.model_validate(result["preferences"])

    return UserWithPreferencesResponse(
        user=user_response,
        preferences=preferences_response,
    )


@router.post("/users/me/membership-changed", status_code=204)
async def membership_changed(
    user_id: AnyStateServiceUserId, request: Request
) -> None:
    """The auth service's notice that the user's plan or organization changed.

    Service token only. The user's next read asks the auth service again, so
    someone removed from an organization does not keep it for the five
    minutes the membership is cached. Send it once the change is visible to
    ``/api/auth/validate``. An account the change suspended has what it runs
    stopped, after the answer and never failing it, and so does someone the
    change left unable to use a shared workspace, for what they run there.

    The body may be ``{"suspended": true}`` or ``{"suspended": false}``, the
    account's suspension after the change, which holds while the auth service
    cannot be asked again; anything else says nothing about it.
    """
    from src.server.services.account import on_membership_changed
    from src.server.services.membership import teams_door_open

    suspended = await _notice_suspended(request) if teams_door_open() else None
    change = await on_membership_changed(user_id, suspended)
    if change.stop_if_suspended:
        from src.server.services.runs.account_stop import stop_if_suspended_soon

        stop_if_suspended_soon(user_id, change.epoch)
    if change.check_shared:
        from src.server.services.shared_workspaces.feed import publish_reach_changed
        from src.server.services.shared_workspaces.turns import (
            stop_shared_work_if_gone_soon,
        )

        stop_shared_work_if_gone_soon(user_id)
        # A team change moves no workspace's row, so no workspace event
        # tells their open feeds; this one does.
        await publish_reach_changed(user_id)


# The hint is a few bytes; a body past this is not one, and is not read on.
_NOTICE_BODY_LIMIT = 1024


async def _notice_suspended(request: Request) -> Optional[bool]:
    # Nothing about the body may fail the notice: a body that cannot be read
    # or parsed (cut off, too deep for the parser) carries no hint.
    try:
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > _NOTICE_BODY_LIMIT:
                return None
        body = json.loads(raw or b"null")
    except Exception:
        return None
    if isinstance(body, dict) and isinstance(body.get("suspended"), bool):
        return body["suspended"]
    return None


@router.put("/users/me", response_model=UserWithPreferencesResponse)
@handle_api_exceptions("update user", logger)
async def update_current_user(
    request: UserUpdate,
    user_id: CurrentUserId,
):
    """Update current user profile fields (not preferences). Partial update."""
    existing = await db_get_user(user_id)
    if not existing:
        raise_not_found("User")

    # DALTON-HOOK(dalton-auth): ignore body email on PUT /users/me when Dalton auth is enabled
    from src.dalton.auth import is_dalton_supabase_auth_enabled

    effective_email = None if is_dalton_supabase_auth_enabled() else request.email

    user = await db_update_user(
        user_id=user_id,
        email=effective_email,
        name=request.name,
        avatar_url=request.avatar_url,
        timezone=request.timezone,
        locale=request.locale,
        onboarding_completed=request.onboarding_completed,
        personalization_completed=request.personalization_completed,
        computer_choice=request.computer_choice,
    )
    if request.computer_choice is not None:
        logger.info(f"User {user_id} chose to work on {request.computer_choice}")

    await invalidate_user_profile_cache(user_id)

    if not user:
        raise_not_found("User")

    preferences = await db_get_user_preferences(user_id)

    user_response = UserResponse.model_validate(user)
    preferences_response = None
    if preferences:
        preferences_response = UserPreferencesResponse.model_validate(preferences)

    logger.info(f"Updated user {user_id}")
    return UserWithPreferencesResponse(
        user=user_response,
        preferences=preferences_response,
    )


@router.get("/users/me/preferences", response_model=UserPreferencesResponse)
@handle_api_exceptions("get preferences", logger)
async def get_preferences(user_id: CurrentUserId):
    """Get user preferences. Raises 404 if user or preferences are not found."""
    user = await db_get_user(user_id)
    if not user:
        raise_not_found("User")

    preferences = await db_get_user_preferences(user_id)
    if not preferences:
        raise_not_found("Preferences")

    return UserPreferencesResponse.model_validate(preferences)


# The keys that moved out of ``other_preference``. Read on input only, to
# re-route a stale client's write; drop with the resolver's legacy read.
LEGACY_MODEL_KEYS = frozenset(MOVED_MODEL_KEYS)

#: The Background model's preference keys before their rename -> after. No
#: reader looks under the old names, so a write to one is refused rather than
#: stored, and the client that sent it learns to reload.
RENAMED_MODEL_KEYS = {
    "preferred_flash_model": "preferred_background_model",
    "flash_follows": "background_follows",
}


def _tuning_400(exc: TuningError) -> HTTPException:
    """The 400 for a tuning value the stored shape does not allow.

    ``TuningError`` already leads its message with the offending field, so the
    detail does not repeat ``exc.field``.
    """
    return HTTPException(status_code=400, detail=str(exc))


def _effective_model_preference(stored: dict, patch: dict) -> dict:
    """The column as it will look once this patch lands, one level deep.

    A cross-key invariant has to hold on the merged state: a patch that only
    deletes a provider names no model at all, so checking the request body alone
    lets it through and leaves a dangling reference behind it.
    """
    merged = dict(stored)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def _validate_model_tuning(model_pref: dict, effective: dict) -> None:
    """Check tuning on both levels — account-wide and per model. Raises 400.

    The account level is checked against the global vocabulary because it is
    chosen with no model in hand and clamped per model at resolve time; a
    profile is checked against its own model's ladder, which is the whole point
    of the per-model layer.
    """
    from src.llms.model_spec import canonical_reasoning_efforts, reasoning_block
    from src.server.services.llm.user_models import model_entry

    try:
        validate_tuning(model_pref, where="model_preference")

        profiles = model_pref.get("profiles")
        if profiles is None:
            return
        if not isinstance(profiles, dict):
            raise HTTPException(
                status_code=400, detail="profiles must be an object keyed by model name"
            )

        for model, profile in profiles.items():
            if profile is None:  # deletes the model's profile
                continue
            if not isinstance(profile, dict):
                raise HTTPException(
                    status_code=400, detail=f"profiles[{model}] must be an object"
                )
            # Anything outside the tuning set is a typo that would sit in the
            # row forever doing nothing, so it is rejected at the boundary.
            unknown = set(profile) - set(PROFILE_FIELDS)
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail=f"profiles[{model}]: unknown settings {sorted(unknown)}; "
                           f"allowed: {sorted(PROFILE_FIELDS)}",
                )
            # One entry, resolved the way the resolver resolves it: a custom
            # model shadows a built-in of the same name, so reading the
            # manifest first would check a shadowed ladder the turn never runs.
            entry = model_entry(effective, model) or {}
            efforts = list(canonical_reasoning_efforts(reasoning_block(entry).get("efforts")))
            validate_tuning(profile, where=f"profiles[{model}]", reasoning_efforts=efforts)
    except TuningError as exc:
        raise _tuning_400(exc) from exc


def _clear_unhonored_efforts(
    model_pref: dict, effective: dict, stored_profiles: dict | None
) -> None:
    """Drop stored efforts the changed catalog no longer offers, in this write.

    ``custom_models`` is the one thing that can narrow a ladder under a profile
    the patch never mentions, and nothing else revisits those, so the level
    would sit in Settings naming a step no turn runs.
    """
    from src.llms.model_spec import canonical_reasoning_efforts, reasoning_block
    from src.server.services.llm.user_models import model_entry

    # Merged by hand: ``_effective_model_preference`` replaces ``profiles``
    # wholesale, so a patch carrying its own would hide the stored ones this
    # exists to reach.
    merged = {**(stored_profiles or {}), **(model_pref.get("profiles") or {})}
    for model, profile in merged.items():
        if not isinstance(profile, dict):
            continue  # already a delete
        effort = profile.get("reasoning_effort")
        if effort is None:
            continue
        entry = model_entry(effective, model) or {}
        if effort in canonical_reasoning_efforts(reasoning_block(entry).get("efforts")):
            continue
        patch = model_pref.setdefault("profiles", {})
        patch[model] = {**(patch.get(model) or {}), "reasoning_effort": None}


def _refuse_renamed_model_keys(*bags: dict | None) -> None:
    """Refuse a key in ``RENAMED_MODEL_KEYS``, in either bag it was once read
    from, naming the key that replaced it."""
    for bag in bags:
        for old, new in RENAMED_MODEL_KEYS.items():
            if bag and old in bag:
                raise HTTPException(
                    status_code=400, detail=f"{old} was renamed to {new}"
                )


def _refuse_server_owned_keys(other_pref: dict | None) -> None:
    """Refuse ``feature_overrides``, which only the server writes: a user sets
    a feature through PUT /features, which refuses the gates they may not set
    (a ``grant`` among them). Refuse the account setup stamp
    (``ACCOUNT_SETUP_KEY``) too, set or cleared: /users/me/onboarding reads it
    as the time the hosted onboarding finished, which a user's write could fake
    or erase."""
    if other_pref and "feature_overrides" in other_pref:
        raise HTTPException(status_code=422, detail="feature_overrides is set through /api/v1/features.")
    if other_pref and ACCOUNT_SETUP_KEY in other_pref:
        raise HTTPException(status_code=422, detail=f"{ACCOUNT_SETUP_KEY} is not a user preference.")


def _validate_default_model_choices(model_pref: dict) -> None:
    """Refuse a ``default_model_scope`` or ``background_follows`` no reader
    acts on. None = key deletion."""
    for key, allowed in (
        ("default_model_scope", DEFAULT_MODEL_SCOPES),
        ("background_follows", BACKGROUND_FOLLOWS),
    ):
        value = model_pref.get(key)
        if value is not None and (not isinstance(value, str) or value not in allowed):
            raise HTTPException(
                status_code=400, detail=f"{key} must be one of {sorted(allowed)}"
            )


def _validate_subagents_default(other_pref: dict) -> None:
    """Refuse a non-boolean ``subagents_default``, which the gate would read as on."""
    value = other_pref.get("subagents_default")
    if value is not None and not isinstance(value, bool):
        raise HTTPException(
            status_code=400, detail="subagents_default must be true, false, or null"
        )


async def _refuse_new_own_models(user_id: str, model_pref: dict, stored: dict) -> None:
    """Refuse adding a custom model or custom provider the user's policy does
    not allow. Removing one, or changing one already saved, stays open."""
    def added(key: str) -> bool:
        before = {e.get("name") for e in stored.get(key) or () if isinstance(e, dict)}
        return any(
            isinstance(e, dict) and e.get("name") not in before
            for e in model_pref.get(key) or ()
        )

    if not (added("custom_models") or added("custom_providers")):
        return
    from src.server.services.policy import OWN_API_KEYS
    from src.server.services.account import require_policy

    (await require_policy(user_id)).require(OWN_API_KEYS, "Connecting a custom model or provider")


def _sets_structured_key(patches: dict[str, dict | None]) -> bool:
    return any(
        (patch or {}).get(key) is not None
        for column, patch in patches.items()
        for key in STRUCTURED_PREFERENCES[column]
    )


@router.put("/users/me/preferences", response_model=UserPreferencesUpdateResponse)
@handle_api_exceptions("update preferences", logger)
async def update_preferences(
    request: UserPreferencesUpdate,
    user_id: CurrentUserId,
):
    """Update user preferences (partial, JSONB merge). Raises 404 if user not found.

    A write that changes the default model also moves the threads still on the
    old one when ``apply_default_to`` (or, without it, the saved
    ``default_model_scope``) says ``existing_threads``; the response counts them.

    ``expect_other_preference`` makes the write conditional on the values its
    client read, for a key written whole: a 409 ``preference_changed`` tells
    the client to read again rather than overwrite another device's change.
    """
    user = await db_get_user(user_id)
    if not user:
        raise_not_found("User")

    # Convert Pydantic models to dicts for JSONB storage.
    # Use exclude_unset=True (not exclude_none=True) so explicitly-sent null
    # values are preserved — the DB layer reads None as a key deletion.
    risk_pref = request.risk_preference.model_dump(exclude_unset=True) if request.risk_preference else None
    investment_pref = request.investment_preference.model_dump(exclude_unset=True) if request.investment_preference else None
    agent_pref = request.agent_preference.model_dump(exclude_unset=True) if request.agent_preference else None
    other_pref = request.other_preference.model_dump(exclude_unset=True) if request.other_preference else None
    model_pref = request.model_preference.model_dump(exclude_unset=True) if request.model_preference else None

    _refuse_renamed_model_keys(model_pref, other_pref)
    _refuse_server_owned_keys(other_pref)

    # DALTON-HOOK(notify-routes): the three notify keys live in
    # model_preference only — a write under other_preference would skip every
    # validation below, so it is refused instead of silently ignored.
    if other_pref and any(
        key in other_pref
        for key in (
            "dalton_notify_targets",
            "dalton_notify_routes",
            "dalton_notify_target_labels",
        )
    ):
        raise HTTPException(
            status_code=400,
            detail="dalton_notify_targets / dalton_notify_routes / dalton_notify_target_labels 只能写在 model_preference 中",
        )

    # The model keys live in their own column now. A client still
    # sending them under other_preference is honored for one release so an old
    # tab does not silently drop the user's settings on the floor.
    if other_pref:
        legacy = {k: other_pref.pop(k) for k in list(other_pref) if k in LEGACY_MODEL_KEYS}
        if legacy:
            model_pref = {**legacy, **(model_pref or {})}

    profile = {
        "risk_preference": risk_pref,
        "investment_preference": investment_pref,
        "agent_preference": agent_pref,
    }
    sets_structured = _sets_structured_key(profile)

    stored = await db_get_user_preferences(user_id) if model_pref else None
    # DALTON-HOOK(data-jobs): hold notify patch inputs for in-lock
    # comparison and track auto-pruned `data:*` routes for in-transaction audit.
    touches_dalton_notify = bool(
        model_pref
        and any(
            notify_key in model_pref
            for notify_key in (
                "dalton_notify_targets",
                "dalton_notify_routes",
                "dalton_notify_target_labels",
            )
        )
    )
    raw_submitted_routes = (
        model_pref.get("dalton_notify_routes") if model_pref else None
    )
    submitted_routes = (
        dict(raw_submitted_routes)
        if isinstance(raw_submitted_routes, dict)
        else raw_submitted_routes
    )

    if model_pref:
        stored_model_pref = (stored or {}).get("model_preference") or {}
        effective = _effective_model_preference(stored_model_pref, model_pref)

        # Providers before models: a model names the provider it runs on.
        if model_pref.get("custom_providers") is not None:
            # DALTON-HOOK(team-credentials): pass user_id so non-holder members cannot save endpoint/connection params
            validate_custom_providers(
                model_pref["custom_providers"], stored_model_pref, user_id=user_id
            )

        # Checked against the merged catalog rather than the request, because a
        # patch that only drops a provider names no model and would otherwise
        # skip this. ``effective`` holds the request's own list by reference, so
        # the normalization this does still reaches the row.
        if "custom_models" in model_pref or "custom_providers" in model_pref:
            validate_custom_models(
                effective.get("custom_models") or [],
                effective.get("custom_providers") or [],
                stored_model_pref,
            )

        await _refuse_new_own_models(user_id, model_pref, stored_model_pref)

        if model_pref.get("custom_models"):
            # DALTON-HOOK(team-credentials): pass user_id so non-holder members cannot save endpoint/connection params
            await refuse_custom_model_endpoints(
                model_pref["custom_models"],
                stored_model_pref.get("custom_models"),
                user_id=user_id,
            )

        _validate_model_tuning(model_pref, effective)
        _validate_default_model_choices(model_pref)
        # DALTON-HOOK(settings-section): validate Dalton model preference keys (catalog membership, dedup, timeout 60..1800).
        # When notify keys are touched, validation and `data:*` route diffing run
        # inside the profile lock below so concurrent writes cannot be overwritten.
        if not touches_dalton_notify:
            from src.dalton.llm.model_prefs import validate_dalton_model_preferences

            try:
                validate_dalton_model_preferences(
                    model_pref,
                    effective_model_preference=effective,
                    stored_model_preference=stored_model_pref,
                )
            except TuningError as exc:
                raise _tuning_400(exc) from exc

        # After validation, so a bad level in the patch still gets its 400 and
        # only levels already in the row are cleared.
        if "custom_models" in model_pref:
            _clear_unhonored_efforts(
                model_pref, effective, stored_model_pref.get("profiles")
            )

    # Validate search_provider / search_depth if present (None = key deletion,
    # allowed). Shape validation only — tier gating happens at resolve time.
    if other_pref and (
        other_pref.get("search_provider") is not None
        or other_pref.get("search_depth") is not None
    ):
        from src.tools.web.manifest import (
            CAPABILITY_SEARCH,
            providers_with_capability,
            search_levels,
        )

        providers = providers_with_capability(CAPABILITY_SEARCH)

        sp = other_pref.get("search_provider")
        if sp is not None and (not isinstance(sp, str) or sp not in providers):
            raise HTTPException(
                status_code=400,
                detail=f"search_provider must be one of {sorted(providers)}",
            )

        sd = other_pref.get("search_depth")
        if sd is not None:
            # Depth names are provider-scoped: validate against the provider
            # in this payload, or any provider when none is being set (the
            # effective provider isn't known at write time).
            valid_depths = search_levels(sp)
            if not isinstance(sd, str) or sd not in valid_depths:
                raise HTTPException(
                    status_code=400,
                    detail=f"search_depth must be one of {sorted(valid_depths)}",
                )

    if other_pref:
        _validate_subagents_default(other_pref)

    # Only a write naming a default key can move threads off the old default.
    changes_default = bool(model_pref) and any(
        key in model_pref for key in DEFAULT_MODEL_KEYS
    )

    # One transaction under the profile lock: the default a write replaces is
    # read where no other write can move it, and the threads move with the
    # write or not at all, so a failed move leaves nothing a retry cannot redo.
    # DALTON-HOOK(data-jobs): use the shared "outside-lock prefetch ->
    # in-lock validation -> at most one redo" helper when notify keys are touched.
    import copy as _copy
    # DALTON-HOOK(report-delivery): keep report-route tx audit helpers in common scope
    from src.dalton.llm.model_prefs import (
        has_pending_report_route_changes,
        record_pending_report_route_changes_in_tx,
        run_with_feishu_group_prefetch,
    )
    from src.dalton.settings import is_dalton_enabled

    base_model_pref = _copy.deepcopy(model_pref)
    base_profile = _copy.deepcopy(profile)
    non_data_submitted_routes = (
        {
            k: v
            for k, v in submitted_routes.items()
            if isinstance(k, str) and not k.strip().lower().startswith("data:")
        }
        if touches_dalton_notify and isinstance(submitted_routes, dict)
        else None
    )

    async def _read_unlocked_routes():
        unlocked_mp = (stored or {}).get("model_preference") or {}
        routes = (
            unlocked_mp.get("dalton_notify_routes")
            if isinstance(unlocked_mp, dict)
            else None
        )
        return routes if isinstance(routes, dict) else None

    async def _run_preferences_in_lock(
        prefetched_feishu_groups, expected_stored_routes
    ):
        attempt_model_pref = _copy.deepcopy(base_model_pref)
        attempt_profile = _copy.deepcopy(base_profile)
        attempt_risk = risk_pref
        attempt_investment = investment_pref
        attempt_agent = agent_pref
        pruned_data_task_routes: dict[str, tuple[list[str], list[str]]] = {}
        attempt_threads_reassigned = 0
        async with get_db_connection() as conn, conn.transaction():
            # One read under the lock serves the default move and the profile
            # check. A structured key is checked against the row the write
            # replaces as well as its vocabulary, because a value the row
            # already holds passes whatever it is. That exemption only holds
            # against the row read here: a read before the lock can be
            # overtaken by another write, and the old value would then be
            # written back over a newer valid one.
            # DALTON-HOOK(data-jobs): also acquire the profile
            # lock when notify keys are touched so `data:*` route comparisons
            # and auto-prune diffs read the locked row before locking task rows.
            locked = (
                await db_lock_user_preferences(user_id, conn=conn)
                if changes_default or sets_structured or touches_dalton_notify
                else None
            )
            before = locked if changes_default else None
            # DALTON-HOOK(data-jobs): re-evaluate `data:*` route
            # guard, target cleanup, and auto-prune diff inside the profile lock
            # against `locked` (never against the unlocked pre-transaction read).
            if attempt_model_pref and touches_dalton_notify:
                from src.dalton.llm.model_prefs import (
                    collect_auto_pruned_data_task_routes,
                    load_bound_dm_targets,
                    reject_direct_data_task_route_edits,
                    validate_dalton_model_preferences,
                    validate_dalton_notify_routes_for_user,
                )

                locked_model_pref = (locked or {}).get("model_preference") or {}
                locked_effective = _effective_model_preference(
                    locked_model_pref, attempt_model_pref
                )
                locked_routes = (
                    locked_model_pref.get("dalton_notify_routes")
                    if isinstance(locked_model_pref, dict)
                    else None
                )
                reject_direct_data_task_route_edits(
                    attempt_model_pref,
                    submitted_routes,
                    locked_routes,
                )
                # DALTON-HOOK(report-delivery): allow bound task-scoped DM targets and enforce REST group rules across all route keys
                bound_dm_targets = await load_bound_dm_targets(user_id, conn=conn)
                validate_dalton_model_preferences(
                    attempt_model_pref,
                    effective_model_preference=locked_effective,
                    stored_model_preference=locked_model_pref,
                    bound_dm_targets=bound_dm_targets,
                )
                pruned_data_task_routes = collect_auto_pruned_data_task_routes(
                    user_id,
                    attempt_model_pref.get("dalton_notify_routes"),
                    locked_routes,
                )
                await validate_dalton_notify_routes_for_user(
                    user_id,
                    submitted_routes,
                    locked_routes,
                    discovered_groups=prefetched_feishu_groups,
                    expected_stored_routes=expected_stored_routes,
                    via_rest=True,
                    conn=conn,  # DALTON-HOOK(dalton-notify): recheck delivery_config mutex inside preference lock tx
                )
            if sets_structured:
                # Every value outside its vocabulary, in any column, in one
                # 422, so a form can mark them all at once. Raising here rolls
                # the transaction back with nothing written.
                attempt_profile, problems = check_profile(attempt_profile, locked)
                if problems:
                    raise HTTPException(
                        status_code=422,
                        detail="; ".join(
                            f"{path}: {message}" for path, message in problems
                        ),
                    )
                attempt_risk, attempt_investment, attempt_agent = (
                    attempt_profile["risk_preference"],
                    attempt_profile["investment_preference"],
                    attempt_profile["agent_preference"],
                )
            prefs_row = await upsert_user_preferences(
                user_id=user_id,
                risk_preference=attempt_risk,
                investment_preference=attempt_investment,
                agent_preference=attempt_agent,
                other_preference=other_pref,
                model_preference=attempt_model_pref,
                conn=conn,
                expect_other_preference=request.expect_other_preference,
            )
            # DALTON-HOOK(report-delivery): record route_update DB audit & claim 10m admin-notify slot only when report routes changed and Dalton is enabled
            if (
                touches_dalton_notify
                and is_dalton_enabled()
                and has_pending_report_route_changes()
            ):
                await record_pending_report_route_changes_in_tx(
                    conn, pref_row=prefs_row
                )
            # DALTON-HOOK(data-jobs): write `action = "auto_prune_target"`
            # audit snapshot and increment version for any auto-pruned `data:*` routes
            # in the same transaction as the preference update.
            if pruned_data_task_routes:
                from src.dalton.autonomy.system_jobs import (
                    record_auto_pruned_data_task_routes,
                )

                await record_auto_pruned_data_task_routes(
                    conn,
                    actor_user_id=str(user_id).strip(),
                    pruned_routes=pruned_data_task_routes,
                )
            if (other_pref or {}).get("claude_code_plan_out") == "credits":
                await credits_unknown(user_id, conn=conn)
            if changes_default:
                attempt_threads_reassigned = await carry_default_change(
                    user_id,
                    before=model_preference_of(before),
                    after=model_preference_of(prefs_row),
                    apply_to=request.apply_default_to,
                    conn=conn,
                )
            return prefs_row, attempt_threads_reassigned

    try:
        # DALTON-HOOK(report-delivery): REST preference writes have no dialogue confirmation
        preferences, threads_reassigned = await run_with_feishu_group_prefetch(
            user_id=user_id,
            submitted_routes=non_data_submitted_routes,
            read_unlocked_routes=_read_unlocked_routes,
            run_in_lock=_run_preferences_in_lock,
            via_rest=True,
        )
    except TuningError as exc:
        raise _tuning_400(exc) from exc
    except PreferenceChanged as exc:
        # The client reads the row again and rebuilds its write on it.
        raise HTTPException(
            status_code=409,
            detail={
                "code": "preference_changed",
                "message": "Preferences changed since they were read",
                "keys": exc.keys,
            },
        ) from None

    await invalidate_user_prefs_cache(user_id)
    await invalidate_user_profile_cache(user_id)

    await maybe_complete_onboarding(user_id)

    logger.info(f"Updated preferences for user {user_id}")
    return UserPreferencesUpdateResponse.model_validate(
        {**preferences, "threads_reassigned": threads_reassigned}
    )

@router.delete("/users/me/preferences", status_code=200)
@handle_api_exceptions("delete preferences", logger)
async def delete_preferences(user_id: CurrentUserId):
    """Clear the user's investing answers and agent settings, and reset
    onboarding_completed to false. Model settings stay: the reset belongs to
    the investing profile, not to the models turns run on. A feature the server
    granted (``granted_override_keys``) stays granted: the user never set it,
    and a grant lost here could not be given back. The account setup stamp
    stays for the same reason (``delete_user_preferences``)."""
    user = await db_get_user(user_id)
    if not user:
        raise_not_found("User")

    # DALTON-HOOK(data-jobs): both primary-admin and regular preference resets share
    # `db_delete_user_preferences`, preserving model settings, grants, account setup,
    # and (for the primary admin) all `dalton_notify*` keys in a single transaction
    # and profile lock without writing an audit entry or bumping `config_version`.
    # DALTON-HOOK(standalone-core): resolve primary admin through access_tiers (reads dalton_credential_holder / dalton_user_roles in local mode)
    from src.dalton.access_tiers import get_primary_admin_user_id

    primary_admin = await get_primary_admin_user_id()
    uid_clean = str(user_id or "").strip()
    reset_kwargs: Dict[str, Any] = {"keep_overrides": granted_override_keys()}
    if primary_admin and uid_clean == primary_admin:
        reset_kwargs["preserve_dalton_notify"] = True
    await db_delete_user_preferences(user_id, **reset_kwargs)
    await invalidate_user_prefs_cache(user_id)
    await invalidate_user_profile_cache(user_id)
    await db_update_user(user_id=user_id, onboarding_completed=False)

    logger.info(f"Cleared preferences and reset onboarding for user {user_id}")
    return {"success": True, "message": "Preferences cleared"}


@router.get("/users/me/onboarding", response_model=OnboardingProgressResponse)
@handle_api_exceptions("get onboarding progress", logger)
async def get_onboarding(user_id: CurrentUserId):
    """Every field null for a user who has not started: no row is written until one is."""
    return await _onboarding_response(user_id, await get_onboarding_progress(user_id))


@router.patch("/users/me/onboarding", response_model=OnboardingProgressResponse)
@handle_api_exceptions("update onboarding progress", logger)
async def patch_onboarding(request: OnboardingProgressPatch, user_id: CurrentUserId):
    """Write only the keys sent; an explicit null clears one. Each onboarding
    surface writes its own keys of one record, so none may overwrite what
    another left out."""
    row = await patch_onboarding_progress(
        user_id, {key: getattr(request, key) for key in request.model_fields_set}
    )
    if row is None:
        raise_not_found("User")
    return await _onboarding_response(user_id, row)


async def _onboarding_response(
    user_id: str, row: Optional[Dict[str, Any]]
) -> OnboardingProgressResponse:
    """The record beside the stamp set when the account's hosted onboarding
    finished, read from preferences without the cache, which could hide a
    fresh stamp for a day from a gate that waits on it."""
    preferences = await db_get_user_preferences(user_id, cached=False) or {}
    stamp = (preferences.get("other_preference") or {}).get(ACCOUNT_SETUP_KEY)
    try:
        at = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        at = None
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return OnboardingProgressResponse.model_validate(
        {**(row or {}), "account_setup_completed_at": at}
    )


class UserModelsResponse(BaseModel):
    models: list[ModelPayer]


@router.get(
    "/users/me/models",
    response_model=UserModelsResponse,
    response_model_exclude_unset=True,
)
async def list_my_models(user_id: ReadUserId):
    """The models this user can pick and who pays for each, for the ``la``
    CLI's model list. ``/api/v1/models`` is the deployment's catalog, the same
    for everyone, and cannot say whose key or plan a model runs on. A row
    leaves out what it has no answer for (``plan``, ``signed_in``, ``needs``)."""
    return UserModelsResponse(models=await model_payers(user_id))


@router.post("/users/me/avatar", response_model=dict)
@handle_api_exceptions("upload avatar", logger)
async def upload_avatar(
    user_id: CurrentUserId,
    file: UploadFile = File(...),
):
    """Upload user avatar to R2 storage and update avatar_url. Returns ``{"avatar_url": "..."}``."""
    user = await db_get_user(user_id)
    if not user:
        raise_not_found("User")

    # Validate file type
    allowed_types = {"image/jpeg", "image/png", "image/gif", "image/webp"}
    if file.content_type not in allowed_types:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail=f"Invalid file type: {file.content_type}")

    content = await file.read()

    # Generate R2 key: avatars/{user_id}.{ext}
    ext = file.filename.split(".")[-1] if file.filename and "." in file.filename else "png"
    key = f"avatars/{user_id}.{ext}"

    # upload_bytes is a synchronous boto3 call; offload it so it doesn't block
    # the event loop during the network round-trip to object storage.
    success = await asyncio.to_thread(upload_bytes, key, content, content_type=file.content_type)
    if not success:
        from fastapi import HTTPException
        raise HTTPException(status_code=500, detail="Failed to upload avatar")

    avatar_url = get_public_url(key)
    await db_update_user(user_id=user_id, avatar_url=avatar_url)

    logger.info(f"Uploaded avatar for user {user_id}: {avatar_url}")
    return {"avatar_url": avatar_url}