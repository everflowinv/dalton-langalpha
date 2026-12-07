"""
Database utility functions for user management.

Provides functions for creating, retrieving, and managing users and
user preferences in PostgreSQL.
"""

import logging
from collections.abc import Collection
from datetime import datetime
from typing import Any, Dict, Optional
from uuid import uuid4

from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Json

from src.llms.preferences import MOVED_MODEL_KEYS, TuningError
from src.server.database.oauth_tokens import CLAUDE_CODE_PROVIDER
from src.server.database.pool import get_db_connection
from src.server.database.shared_workspaces import HOLDER_PREFIX
from src.server.database.user_lock import lock_user_profile
from src.server.models.onboarding import ACCOUNT_SETUP_KEY
from src.server.models.profile_vocabulary import structured_preferences
from src.server.utils.db import UpdateQueryBuilder
from src.dalton.credentials import try_resolve_credential_holder_id_async  # DALTON-HOOK(team-credentials): async non-throwing team credential holder resolution for profile reads

logger = logging.getLogger(__name__)

# DALTON-HOOK(user-defaults): where a user created without a timezone lands,
# and the one approval a fresh account already carries. Written on the INSERT
# only, so an existing row is never revisited by a later upsert.
DEFAULT_USER_TIMEZONE = "Asia/Hong_Kong"
DEFAULT_OTHER_PREFERENCE = {"auto_approve_handoffs": True}
# The timezone slot of ``create_user_from_auth``'s statement: the INSERT falls
# back to the default, the conflict-update refreshes with the raw value only.
_TZ_INSERT = "COALESCE(NULLIF(%s, ''), %s)"
_TZ_REFRESH = "COALESCE(NULLIF(%s, ''), users.timezone)"

# DALTON-HOOK(member-removal): holder lookup on a caller's transaction without leaving it aborted
async def _resolve_holder_in_tx(user_id: str, conn=None):
    """Resolve the team credential holder, on ``conn`` when given.

    The resolver degrades instead of raising, so a SQL error inside it would
    leave the caller's transaction aborted; a savepoint rolls that back.
    """
    if conn is None:
        return await try_resolve_credential_holder_id_async(user_id)
    import psycopg
    from psycopg import pq

    result = (user_id, True)
    async with conn.transaction():
        result = await try_resolve_credential_holder_id_async(user_id, conn=conn)
        if conn.info.transaction_status == pq.TransactionStatus.INERROR:
            result = (user_id, True)
            raise psycopg.Rollback()
    return result



def _has_oauth(alias: str = "users") -> str:
    return (
        f"EXISTS (SELECT 1 FROM user_oauth_tokens WHERE user_oauth_tokens.user_id = {alias}.user_id"
        f" AND user_oauth_tokens.provider <> '{CLAUDE_CODE_PROVIDER}') AS has_oauth_token"
    )


# Computed columns appended to user SELECT queries for gate logic.
def _gate_cols(alias: str = "users") -> str:
    """Return the has_api_key + has_oauth_token EXISTS subqueries for a given table alias."""
    return (
        f"EXISTS (SELECT 1 FROM user_api_keys WHERE user_api_keys.user_id = {alias}.user_id) AS has_api_key,\n"
        f"                    {_has_oauth(alias)}"
    )

_HAS_API_KEY = "EXISTS (SELECT 1 FROM user_api_keys WHERE user_api_keys.user_id = users.user_id) AS has_api_key"
_HAS_OAUTH = _has_oauth()
# DALTON-HOOK(team-credentials): the gate reads the shared credential
# holder's tokens; the Claude Code provider is excluded here too, so a setup
# token counts for no one as an OAuth connection.
_HAS_API_KEY_CRED = "EXISTS (SELECT 1 FROM user_api_keys WHERE user_api_keys.user_id = %s) AS has_api_key"
_HAS_OAUTH_CRED = (
    "EXISTS (SELECT 1 FROM user_oauth_tokens WHERE user_oauth_tokens.user_id = %s"
    f" AND user_oauth_tokens.provider <> '{CLAUDE_CODE_PROVIDER}') AS has_oauth_token"
)


# ==================== User Operations ====================


async def create_user(
    user_id: str,
    email: Optional[str] = None,
    name: Optional[str] = None,
    avatar_url: Optional[str] = None,
    timezone: Optional[str] = None,
    locale: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create a new user.

    Args:
        user_id: External auth ID (e.g., from Clerk, Auth0)
        email: User email
        name: User display name
        avatar_url: URL to user avatar
        timezone: User timezone (e.g., 'America/New_York')
        locale: User locale (e.g., 'en-US')

    Returns:
        Created user dict

    Raises:
        ValueError: If user already exists
    """
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            # Check if user already exists
            await cur.execute(
                "SELECT user_id FROM users WHERE user_id = %s",
                (user_id,)
            )
            existing = await cur.fetchone()
            if existing:
                raise ValueError(f"User {user_id} already exists")

            # Insert new user
            # DALTON-HOOK(user-defaults): a first account without a timezone
            # lands in the home office zone; the login flow's browser timezone
            # arrives non-empty and is kept as-is.
            timezone = (timezone or "").strip() or DEFAULT_USER_TIMEZONE
            cred_user_id, cred_status_unavailable = await try_resolve_credential_holder_id_async(user_id)  # DALTON-HOOK(team-credentials): resolve credential status from holder (async, cold-start non-throwing)
            if cred_user_id != user_id:
                await cur.execute("""
                    INSERT INTO users (
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, FALSE, NOW(), NOW())
                    RETURNING
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed,
                        COALESCE(personalization_completed, FALSE) AS personalization_completed,
                        auth_provider,
                        created_at, updated_at, last_login_at,
                        """ + _HAS_API_KEY_CRED + """,
                        """ + _HAS_OAUTH_CRED + """
                """, (user_id, email, name, avatar_url, timezone, locale, cred_user_id, cred_user_id))
            else:
                await cur.execute("""
                    INSERT INTO users (
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, FALSE, NOW(), NOW())
                    RETURNING
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed,
                        COALESCE(personalization_completed, FALSE) AS personalization_completed,
                        auth_provider,
                        created_at, updated_at, last_login_at,
                        """ + _HAS_API_KEY + """,
                        """ + _HAS_OAUTH + """
                """, (user_id, email, name, avatar_url, timezone, locale))

            result = await cur.fetchone()

            # Ensure a preferences row exists so the user can configure
            # models/BYOK without completing onboarding first.
            # DALTON-HOOK(user-defaults): seed the defaults a new account
            # starts with; DO NOTHING leaves an existing row's explicit
            # choices (including a later false) standing.
            await cur.execute("""
                INSERT INTO user_preferences (user_preference_id, user_id, other_preference, created_at, updated_at)
                VALUES (gen_random_uuid(), %s, %s::jsonb, NOW(), NOW())
                ON CONFLICT (user_id) DO NOTHING
            """, (user_id, Json(DEFAULT_OTHER_PREFERENCE)))

            # DALTON-HOOK(dalton-auth): idempotently seed dalton_user_roles on first user creation in Supabase auth mode
            from src.dalton.auth.roles import maybe_seed_user_role_on_login

            await maybe_seed_user_role_on_login(user_id=user_id, email=email, conn=conn)

            logger.info(f"[user_db] create_user user_id={user_id}")
            user_out = dict(result)
            # DALTON-HOOK(team-credentials): flag unavailable team credential status on cold-start failure
            if cred_status_unavailable:
                user_out["credential_status_unavailable"] = True
            return user_out


async def find_user_by_email(email: str) -> Optional[Dict[str, Any]]:
    """Find a user by email address (for legacy migration lookup)."""
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("""
                SELECT
                    user_id, email, name, avatar_url, timezone, locale,
                    onboarding_completed,
                    COALESCE(personalization_completed, FALSE) AS personalization_completed,
                    auth_provider,
                    created_at, updated_at, last_login_at,
                    """ + _HAS_API_KEY + """,
                    """ + _HAS_OAUTH + """
                FROM users
                WHERE email = %s
                LIMIT 1
            """, (email,))
            result = await cur.fetchone()
            return dict(result) if result else None


async def migrate_user_id(old_user_id: str, new_user_id: str) -> Optional[Dict[str, Any]]:
    """Update a user's PK from old_user_id to new_user_id.

    Requires ON UPDATE CASCADE on all FK constraints so child tables
    (workspaces, watchlists, etc.) update automatically.
    """
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("""
                UPDATE users SET user_id = %s, updated_at = NOW()
                WHERE user_id = %s
                RETURNING
                    user_id, email, name, avatar_url, timezone, locale,
                    onboarding_completed,
                    COALESCE(personalization_completed, FALSE) AS personalization_completed,
                    auth_provider,
                    created_at, updated_at, last_login_at,
                    """ + _HAS_API_KEY + """,
                    """ + _HAS_OAUTH + """
            """, (new_user_id, old_user_id))
            result = await cur.fetchone()
            if result:
                logger.info(f"[user_db] migrate_user_id {old_user_id} -> {new_user_id}")
            return dict(result) if result else None


async def create_user_from_auth(
    user_id: str,
    email: Optional[str] = None,
    name: Optional[str] = None,
    avatar_url: Optional[str] = None,
    auth_provider: Optional[str] = None,
    timezone: Optional[str] = None,
    locale: Optional[str] = None,
    conn: Any = None,  # DALTON-HOOK(member-removal): allow /auth/sync to reuse its account-locked transaction conn
) -> Dict[str, Any]:
    """Create a new user from Supabase auth data.

    Uses ON CONFLICT DO UPDATE so it's idempotent — if the user already
    exists it just refreshes their profile fields.  ``auth_provider``,
    ``timezone``, and ``locale`` are only written when the existing value
    is NULL (lazy backfill on next login).
    """
    # DALTON-HOOK(user-defaults): the timezone default feeds the INSERT only —
    # the conflict-update keeps reading the raw value, so a login never writes
    # the default over an existing row, not even one still holding NULL.
    timezone = (timezone or "").strip() or None
    cred_user_id, cred_status_unavailable = await _resolve_holder_in_tx(user_id, conn)  # DALTON-HOOK(member-removal): savepoint-protected holder lookup on the caller's transaction
    async with get_db_connection(conn) as conn:  # DALTON-HOOK(member-removal): reuse caller transaction conn when provided
        async with conn.cursor(row_factory=dict_row) as cur:
            # DALTON-HOOK(user-defaults): the user row and its seeded
            # preference commit together, and the seed merges rather than
            # yields. Each statement commits on its own otherwise, so on
            # concurrent first logins the request that loses the insert race
            # may write its blank preference row first; the winner — the only
            # one whose upsert inserted (xmax = 0) — must still land the
            # default, while a user who already existed keeps every explicit
            # value: the conflict update fires only for a fresh insert.
            async with conn.transaction():
                if cred_user_id != user_id:
                    await cur.execute("""
                        INSERT INTO users (
                            user_id, email, name, avatar_url, auth_provider,
                            timezone, locale,
                            onboarding_completed, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, """ + _TZ_INSERT + """, %s, FALSE, NOW(), NOW())
                        ON CONFLICT (user_id) DO UPDATE
                        SET
                            email = COALESCE(EXCLUDED.email, users.email),
                            name = COALESCE(EXCLUDED.name, users.name),
                            avatar_url = COALESCE(EXCLUDED.avatar_url, users.avatar_url),
                            auth_provider = COALESCE(users.auth_provider, EXCLUDED.auth_provider),
                            timezone = """ + _TZ_REFRESH + """,
                            locale = COALESCE(EXCLUDED.locale, users.locale),
                            updated_at = NOW()
                        RETURNING
                            user_id, email, name, avatar_url, timezone, locale,
                            onboarding_completed,
                            COALESCE(personalization_completed, FALSE) AS personalization_completed,
                            auth_provider,
                            created_at, updated_at, last_login_at,
                            (xmax = 0) AS inserted_now,
                            """ + _HAS_API_KEY_CRED + """,
                            """ + _HAS_OAUTH_CRED + """
                    """, (user_id, email, name, avatar_url, auth_provider, timezone, DEFAULT_USER_TIMEZONE, locale, timezone, cred_user_id, cred_user_id))
                else:
                    await cur.execute("""
                        INSERT INTO users (
                            user_id, email, name, avatar_url, auth_provider,
                            timezone, locale,
                            onboarding_completed, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, """ + _TZ_INSERT + """, %s, FALSE, NOW(), NOW())
                        ON CONFLICT (user_id) DO UPDATE
                        SET
                            email = COALESCE(EXCLUDED.email, users.email),
                            name = COALESCE(EXCLUDED.name, users.name),
                            avatar_url = COALESCE(EXCLUDED.avatar_url, users.avatar_url),
                            auth_provider = COALESCE(users.auth_provider, EXCLUDED.auth_provider),
                            timezone = """ + _TZ_REFRESH + """,
                            locale = COALESCE(EXCLUDED.locale, users.locale),
                            updated_at = NOW()
                        RETURNING
                            user_id, email, name, avatar_url, timezone, locale,
                            onboarding_completed,
                            COALESCE(personalization_completed, FALSE) AS personalization_completed,
                            auth_provider,
                            created_at, updated_at, last_login_at,
                            (xmax = 0) AS inserted_now,
                            """ + _HAS_API_KEY + """,
                            """ + _HAS_OAUTH + """
                    """, (user_id, email, name, avatar_url, auth_provider, timezone, DEFAULT_USER_TIMEZONE, locale, timezone))
                result = await cur.fetchone()

                # Ensure a preferences row exists so the user can configure
                # models/BYOK without completing onboarding first. The merge
                # only runs for a row this call inserted; a losing racer's
                # blank row gets the default folded in, an existing user's
                # explicit values stay theirs.
                inserted_now = bool(result.get("inserted_now"))
                await cur.execute("""
                    INSERT INTO user_preferences (
                        user_preference_id, user_id, other_preference, created_at, updated_at
                    )
                    VALUES (gen_random_uuid(), %s, %s::jsonb, NOW(), NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET other_preference =
                            COALESCE(user_preferences.other_preference, '{}'::jsonb) || %s::jsonb,
                        updated_at = NOW()
                    WHERE %s
                """, (
                    user_id,
                    Json(DEFAULT_OTHER_PREFERENCE if inserted_now else {}),
                    Json(DEFAULT_OTHER_PREFERENCE),
                    inserted_now,
                ))

                # DALTON-HOOK(dalton-auth): idempotently seed dalton_user_roles atomically with auth user creation
                from src.dalton.auth.roles import maybe_seed_user_role_on_login

                await maybe_seed_user_role_on_login(user_id=user_id, email=email, conn=conn)

            logger.info(f"[user_db] create_user_from_auth user_id={user_id}")
            user_out = dict(result)
            # DALTON-HOOK(team-credentials): flag unavailable team credential status on cold-start failure
            if cred_status_unavailable:
                user_out["credential_status_unavailable"] = True
            return user_out


# DALTON-HOOK(colleague-dispatch): allow callers holding a transaction to reuse their connection
async def get_user(user_id: str, *, conn: Any = None) -> Optional[Dict[str, Any]]:
    """
    Get user by ID.

    Args:
        user_id: User ID
        conn: Optional existing DB connection to reuse within a transaction

    Returns:
        User dict or None if not found
    """
    # DALTON-HOOK(member-removal): reuse caller transaction conn for team credential holder lookup (async, cold-start non-throwing)
    # DALTON-HOOK(member-removal): savepoint-protected holder lookup on the caller's transaction
    cred_user_id, cred_status_unavailable = await _resolve_holder_in_tx(user_id, conn)
    async with get_db_connection(conn) as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            if cred_user_id != user_id:
                await cur.execute("""
                    SELECT
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed,
                        COALESCE(personalization_completed, FALSE) AS personalization_completed,
                        auth_provider, computer_choice,
                        created_at, updated_at, last_login_at,
                        """ + _HAS_API_KEY_CRED + """,
                        """ + _HAS_OAUTH_CRED + """
                    FROM users
                    WHERE user_id = %s
                """, (cred_user_id, cred_user_id, user_id))
            else:
                await cur.execute("""
                    SELECT
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed,
                        COALESCE(personalization_completed, FALSE) AS personalization_completed,
                        auth_provider, computer_choice,
                        created_at, updated_at, last_login_at,
                        """ + _HAS_API_KEY + """,
                        """ + _HAS_OAUTH + """
                    FROM users
                    WHERE user_id = %s
                """, (user_id,))

            result = await cur.fetchone()
            if not result:
                return None
            user_out = dict(result)
            # DALTON-HOOK(team-credentials): flag unavailable team credential status on cold-start failure
            if cred_status_unavailable:
                user_out["credential_status_unavailable"] = True
            return user_out


async def update_user(
    user_id: str,
    email: Optional[str] = None,
    name: Optional[str] = None,
    avatar_url: Optional[str] = None,
    timezone: Optional[str] = None,
    locale: Optional[str] = None,
    onboarding_completed: Optional[bool] = None,
    personalization_completed: Optional[bool] = None,
    last_login_at: Optional[datetime] = None,
    auth_provider: Optional[str] = None,
    computer_choice: Optional[str] = None,
    conn: Any = None,  # DALTON-HOOK(member-removal): allow /auth/sync to reuse its account-locked transaction conn
) -> Optional[Dict[str, Any]]:
    """
    Update user profile fields.

    Only updates fields that are provided (not None).

    Args:
        user_id: User ID
        email: New email
        name: New name
        avatar_url: New avatar URL
        timezone: New timezone
        locale: New locale
        onboarding_completed: New onboarding status
        personalization_completed: New personalization status
        last_login_at: New last login timestamp
        auth_provider: Authentication provider (e.g. google, github, email)
        computer_choice: Where the user works, ``own_machine`` or ``cloud``

    Returns:
        Updated user dict or None if user not found
    """
    builder = UpdateQueryBuilder()
    builder.add_field("email", email)
    builder.add_field("name", name)
    builder.add_field("avatar_url", avatar_url)
    builder.add_field("timezone", timezone)
    builder.add_field("locale", locale)
    builder.add_field("onboarding_completed", onboarding_completed)
    builder.add_field("personalization_completed", personalization_completed)
    builder.add_field("last_login_at", last_login_at)
    builder.add_field("auth_provider", auth_provider)
    builder.add_field("computer_choice", computer_choice)

    if not builder.has_updates():
        return await get_user(user_id, conn=conn)  # DALTON-HOOK(member-removal): reuse caller conn when provided

    cred_user_id, cred_status_unavailable = await _resolve_holder_in_tx(user_id, conn)  # DALTON-HOOK(member-removal): savepoint-protected holder lookup on the caller's transaction
    returning_columns = [
        "user_id", "email", "name", "avatar_url", "timezone", "locale",
        "onboarding_completed",
        "COALESCE(personalization_completed, FALSE) AS personalization_completed",
        "auth_provider", "computer_choice",
        "created_at", "updated_at", "last_login_at",
        _HAS_API_KEY_CRED if cred_user_id != user_id else _HAS_API_KEY,
        _HAS_OAUTH_CRED if cred_user_id != user_id else _HAS_OAUTH,
    ]

    query, params = builder.build(
        table="users",
        where_clause="user_id = %s",
        where_params=[user_id],
        returning_columns=returning_columns,
    )
    if cred_user_id != user_id:
        params = (*params, cred_user_id, cred_user_id)

    async with get_db_connection(conn) as conn:  # DALTON-HOOK(member-removal): reuse caller transaction conn when provided
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)

            result = await cur.fetchone()
            if result:
                logger.info(f"[user_db] update_user user_id={user_id}")
                user_out = dict(result)
                # DALTON-HOOK(team-credentials): flag unavailable team credential status on cold-start failure
                if cred_status_unavailable:
                    user_out["credential_status_unavailable"] = True
                return user_out
            return None


async def upsert_user(
    user_id: str,
    email: Optional[str] = None,
    name: Optional[str] = None,
    avatar_url: Optional[str] = None,
    timezone: Optional[str] = None,
    locale: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Create or update user (upsert).

    If user exists, updates their profile. If not, creates a new user.

    Args:
        user_id: External auth ID
        email: User email
        name: User display name
        avatar_url: URL to user avatar
        timezone: User timezone
        locale: User locale

    Returns:
        User dict (created or updated)
    """
    cred_user_id, cred_status_unavailable = await try_resolve_credential_holder_id_async(user_id)  # DALTON-HOOK(team-credentials): resolve credential status from holder (async, cold-start non-throwing)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            if cred_user_id != user_id:
                await cur.execute("""
                    INSERT INTO users (
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, FALSE, NOW(), NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET
                        email = COALESCE(EXCLUDED.email, users.email),
                        name = COALESCE(EXCLUDED.name, users.name),
                        avatar_url = COALESCE(EXCLUDED.avatar_url, users.avatar_url),
                        timezone = COALESCE(EXCLUDED.timezone, users.timezone),
                        locale = COALESCE(EXCLUDED.locale, users.locale),
                        updated_at = NOW()
                    RETURNING
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed,
                        COALESCE(personalization_completed, FALSE) AS personalization_completed,
                        auth_provider,
                        created_at, updated_at, last_login_at,
                        """ + _HAS_API_KEY_CRED + """,
                        """ + _HAS_OAUTH_CRED + """
                """, (user_id, email, name, avatar_url, timezone, locale, cred_user_id, cred_user_id))
            else:
                await cur.execute("""
                    INSERT INTO users (
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, FALSE, NOW(), NOW())
                    ON CONFLICT (user_id) DO UPDATE
                    SET
                        email = COALESCE(EXCLUDED.email, users.email),
                        name = COALESCE(EXCLUDED.name, users.name),
                        avatar_url = COALESCE(EXCLUDED.avatar_url, users.avatar_url),
                        timezone = COALESCE(EXCLUDED.timezone, users.timezone),
                        locale = COALESCE(EXCLUDED.locale, users.locale),
                        updated_at = NOW()
                    RETURNING
                        user_id, email, name, avatar_url, timezone, locale,
                        onboarding_completed,
                        COALESCE(personalization_completed, FALSE) AS personalization_completed,
                        auth_provider,
                        created_at, updated_at, last_login_at,
                        """ + _HAS_API_KEY + """,
                        """ + _HAS_OAUTH + """
                """, (user_id, email, name, avatar_url, timezone, locale))

            result = await cur.fetchone()
            logger.info(f"[user_db] upsert_user user_id={user_id}")
            user_out = dict(result)
            # DALTON-HOOK(team-credentials): flag unavailable team credential status on cold-start failure
            if cred_status_unavailable:
                user_out["credential_status_unavailable"] = True
            return user_out


# ==================== User Preferences Operations ====================


_USER_PREFS_TTL = 86400  # 24h — freshness via explicit invalidation

# Cached-shape version, as for the profile below. A migration that rewrites
# these rows in raw SQL, as 072 renamed the Background slot's keys and 121
# granted the Claude sign-in, passes no application write path, so it bumps
# this to retire every row cached before.
# DALTON-HOOK(prefs-cache-shape): 096 rewrites agent_preference in raw SQL
# (output_format becomes a ranking) without bumping these, so a cached row
# would serve the pre-096 value for up to a day after the upgrade.
_USER_PREFS_SHAPE = 3


def _user_prefs_cache_key(user_id: str) -> str:
    return f"user_prefs:v{_USER_PREFS_SHAPE}:{user_id}"


# DALTON-HOOK(dalton-notify): allow callers holding a DB connection to reuse it without nested pool checkout
async def get_user_preferences(
    user_id: str,
    *,
    cached: bool = True,
    conn: Any = None,
) -> Optional[Dict[str, Any]]:
    """
    Get user preferences (cached in Redis).

    Result is cached for up to ``_USER_PREFS_TTL`` seconds.  The cache is
    explicitly invalidated by ``invalidate_user_prefs_cache`` whenever
    preferences are written or deleted.

    Args:
        user_id: User ID
        cached: False reads the row itself and leaves the cache alone, for a
            read that must see the latest write: a read that misses the cache
            as a write commits can put the old value back for the TTL.
        conn: Optional already-acquired DB connection to reuse instead of
            checking out a second connection from the pool.

    Returns:
        Preferences dict or None if not found
    """
    import json as _json
    from src.utils.cache.redis_cache import get_cache_client

    cache_key = _user_prefs_cache_key(user_id)
    cache = get_cache_client()
    use_cache = cached and cache.enabled and cache.client
    if use_cache:
        try:
            hit = await cache.client.get(cache_key)
            if hit is not None:
                return _json.loads(hit) if hit != b"null" else None
        except Exception:
            pass  # Redis down — fall through to DB

    # DALTON-HOOK(dalton-notify): reuse caller's connection when provided
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("""
                SELECT
                    user_preference_id, user_id,
                    risk_preference, investment_preference,
                    agent_preference, other_preference, model_preference,
                    created_at, updated_at
                FROM user_preferences
                WHERE user_id = %s
            """, (user_id,))

            row = await cur.fetchone()
            result = dict(row) if row else None

    if use_cache:
        try:
            await cache.client.set(
                cache_key,
                _json.dumps(result, default=str) if result else b"null",
                ex=_USER_PREFS_TTL,
            )
        except Exception:
            pass

    return result


async def invalidate_user_prefs_cache(user_id: str) -> None:
    """Delete the cached ``get_user_preferences`` result so the next call hits the DB."""
    from src.utils.cache.redis_cache import get_cache_client

    cache = get_cache_client()
    if cache.enabled and cache.client:
        try:
            await cache.client.delete(_user_prefs_cache_key(user_id))
        except Exception:
            pass


def _split_updates_and_deletes(data: Optional[Dict[str, Any]]) -> tuple[Dict[str, Any], list[str]]:
    """Split a patch into the keys it sets and the keys it deletes (value ``None``)."""
    if not data:
        return {}, []
    updates = {}
    deletes = []
    for key, value in data.items():
        if value is None:
            deletes.append(key)
        else:
            updates[key] = value
    return updates, deletes


def _mirror_moved_deletes(
    model_preference: Optional[Dict[str, Any]],
    other_preference: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Clear a moved key out of the pre-move column when the model column clears it.

    The deep merge reads ``null`` as a delete rather than storing it, and
    ``get_model_preference`` reads ``other_preference`` underneath for exactly
    these keys, so a clear applied to one column alone is answered by the old
    value on the next read. Done here because every writer reaches this
    function, and one that forgot would resurrect a setting the user cleared.
    """
    deletes = {
        key: None
        for key, value in (model_preference or {}).items()
        if value is None and key in MOVED_MODEL_KEYS
    }
    if not deletes:
        return other_preference
    # An explicit value from the caller wins: it named the column outright.
    return {**deletes, **(other_preference or {})}


def _validate_model_shape(model_preference: Optional[Dict[str, Any]]) -> None:
    """Reject a ``profiles`` bag the merge cannot interpret.

    Enforced here rather than at the HTTP layer because other writers reach this
    function directly, and a shape error raised past them would surface as a 500
    where the same payload gets a 400 through the API.
    """
    profiles = (model_preference or {}).get("profiles")
    if profiles is None:
        return
    if not isinstance(profiles, dict):
        raise TuningError(
            "profiles",
            "model_preference.profiles must be a map of model name to settings",
        )
    for name, entry in profiles.items():
        if entry is not None and not isinstance(entry, dict):
            raise TuningError(
                "profiles",
                f"model_preference.profiles[{name}] must be an object or null",
            )


#: The JSONB preference columns, and whether a patch merges into nested objects.
#: Only ``model_preference`` does: its ``profiles`` bag is keyed by model name,
#: so a patch for one model has to leave the other models standing. The four
#: beside it are rewritten whole by their callers, which depend on a shallow
#: write to shrink a nested bag — ``other_preference.feature_overrides`` loses a
#: key exactly that way.
_PREF_COLUMNS: tuple[tuple[str, bool], ...] = (
    ("risk_preference", False),
    ("investment_preference", False),
    ("agent_preference", False),
    ("other_preference", False),
    ("model_preference", True),
)


def _insert_value(deep: bool) -> str:
    """The column's value on a fresh row. A deep column runs its patch through
    the merge so a ``null`` deletes rather than being stored literally."""
    return "jsonb_deep_merge('{}'::jsonb, %s::jsonb)" if deep else "%s::jsonb"


def _merge_clause(column: str, deep: bool) -> str:
    existing = f"COALESCE(user_preferences.{column}, '{{}}'::jsonb)"
    if deep:
        return f"{column} = jsonb_deep_merge({existing}, COALESCE(%s::jsonb, '{{}}'::jsonb))"
    return f"{column} = ({existing} - %s::text[]) || COALESCE(%s::jsonb, '{{}}'::jsonb)"


def _replace_clause(column: str, deep: bool) -> str:
    return f"{column} = CASE WHEN %s THEN {_insert_value(deep)} ELSE user_preferences.{column} END"


_SET_JOIN = ",\n                        "
_PREF_COLUMN_LIST = ", ".join(column for column, _ in _PREF_COLUMNS)
_PREF_INSERT_VALUES = ", ".join(_insert_value(deep) for _, deep in _PREF_COLUMNS)
_PREF_MERGE_SET = _SET_JOIN.join(_merge_clause(c, d) for c, d in _PREF_COLUMNS)
_PREF_REPLACE_SET = _SET_JOIN.join(_replace_clause(c, d) for c, d in _PREF_COLUMNS)
_PREF_RETURNING = (
    f"user_preference_id, user_id, {_PREF_COLUMN_LIST}, created_at, updated_at"
)


class PreferenceChanged(Exception):
    """A write expected keys of ``other_preference`` to hold values they no
    longer hold, so nothing was written."""

    def __init__(self, keys: list[str]):
        super().__init__(f"other_preference changed: {', '.join(keys)}")
        self.keys = keys


def _expectation_sql(expected: Dict[str, Any]) -> tuple[str, list[Any]]:
    """The update's guard: each named key still holds what the caller read.

    A stored JSON ``null`` reads as absent, as the merge never keeps one, so
    an expectation of ``None`` matches a missing key either way.
    """
    clauses = [
        "NULLIF(user_preferences.other_preference -> %s::text, 'null'::jsonb) IS NOT DISTINCT FROM %s::jsonb"
        for _ in expected
    ]
    params: list[Any] = []
    for key, value in expected.items():
        params.extend([key, None if value is None else Json(value)])
    return " AND ".join(clauses), params


async def upsert_user_preferences(
    user_id: str,
    risk_preference: Optional[Dict[str, Any]] = None,
    investment_preference: Optional[Dict[str, Any]] = None,
    agent_preference: Optional[Dict[str, Any]] = None,
    other_preference: Optional[Dict[str, Any]] = None,
    model_preference: Optional[Dict[str, Any]] = None,
    replace: bool = False,
    conn=None,
    expect_other_preference: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create or update a user's preferences, merging each column that is passed.

    A ``None`` value deletes its key; under ``model_preference`` that holds at
    any depth, so ``{"profiles": {"m1": None}}`` drops one model's overrides and
    leaves its siblings, and clearing a key 034 moved clears its pre-move copy
    too. ``replace=True`` overwrites each provided column whole.

    ``expect_other_preference`` names keys with the value each held when the
    caller read it (``None`` = absent). The write lands only if all still do,
    checked by the statement that writes, else ``PreferenceChanged``: a key
    written whole from a stale read would otherwise drop another device's
    change, a revoked grant coming back among them.
    """
    _validate_model_shape(model_preference)
    other_preference = _mirror_moved_deletes(model_preference, other_preference)

    patches: dict[str, Optional[Dict[str, Any]]] = {
        "risk_preference": risk_preference,
        "investment_preference": investment_preference,
        "agent_preference": agent_preference,
        "other_preference": other_preference,
        "model_preference": model_preference,
    }

    insert_params: list[Any] = []
    set_params: list[Any] = []
    for column, deep in _PREF_COLUMNS:
        patch = patches[column]
        # A deep column keeps its nulls: the merge function reads them as
        # deletes, wherever they sit. A shallow one has them split off into the
        # ``- text[]`` its clause subtracts.
        value = patch if deep else _split_updates_and_deletes(patch)[0]
        insert_params.append(Json(value or {}))
        if replace:
            set_params.extend([patch is not None, Json(value or {})])
        elif deep:
            set_params.append(Json(patch) if patch else None)
        else:
            updates, deletes = _split_updates_and_deletes(patch)
            set_params.extend([deletes, Json(updates) if updates else None])

    row_params = [str(uuid4()), user_id, *insert_params]
    if expect_other_preference:
        # With no row every key is absent, so a fresh row is made only when
        # every expectation is None; an existing row goes to the update's guard.
        guard, guard_params = _expectation_sql(expect_other_preference)
        source = (
            f"SELECT %s::uuid, %s, {_PREF_INSERT_VALUES}, NOW(), NOW()\n"
            "        WHERE %s OR EXISTS (SELECT 1 FROM user_preferences WHERE user_id = %s)"
        )
        row_params += [
            all(v is None for v in expect_other_preference.values()),
            user_id,
        ]
        where = f"\n        WHERE {guard}"
    else:
        source = f"VALUES (%s, %s, {_PREF_INSERT_VALUES}, NOW(), NOW())"
        guard_params, where = [], ""

    sql = f"""
        INSERT INTO user_preferences (
            user_preference_id, user_id, {_PREF_COLUMN_LIST}, created_at, updated_at
        )
        {source}
        ON CONFLICT (user_id) DO UPDATE
        SET
                        {_PREF_REPLACE_SET if replace else _PREF_MERGE_SET},
                        updated_at = NOW(){where}
        RETURNING {_PREF_RETURNING}
    """

    async with get_db_connection(conn) as conn, conn.transaction():
        async with conn.cursor(row_factory=dict_row) as cur:
            await lock_user_profile(cur, user_id)
            await cur.execute(sql, [*row_params, *set_params, *guard_params])
            result = await cur.fetchone()
            if result is None:
                raise PreferenceChanged(sorted(expect_other_preference or {}))
            logger.info(f"[user_db] upsert_user_preferences user_id={user_id} replace={replace}")
            return dict(result)


async def lock_user_preferences(user_id: str, *, conn) -> Optional[Dict[str, Any]]:
    """Take the profile lock in the caller's transaction and read the row under it.

    For a write that acts on the value it replaces: the cached read can be
    stale, and a read before the lock can be overtaken by another write.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await lock_user_profile(cur, user_id)
        await cur.execute(
            f"SELECT {_PREF_RETURNING} FROM user_preferences WHERE user_id = %s",
            (user_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


#: Model settings that live in ``other_preference``: the legacy copies of the
#: moved keys, and the model-adjacent keys that stay there by design (the web's
#: ``MODEL_PREF_KEYS`` names the same split).
_KEPT_MODEL_KEYS: frozenset[str] = frozenset(MOVED_MODEL_KEYS) | {
    "starred_models",
    "hidden_quick_access_models",
    "favorites_starred_only",
    "claude_code_plan_out",
    "search_provider",
    "search_depth",
}


async def delete_user_preferences(  # DALTON-HOOK(data-jobs): allow callers to delete inside an existing transaction and profile lock
    user_id: str,
    conn=None,
    *,
    keep_overrides: Collection[str] = (),
    preserve_dalton_notify: bool = False,
) -> bool:
    """
    Delete a user's preferences, except their model settings, the
    ``feature_overrides`` named in ``keep_overrides`` and the account setup
    stamp (``ACCOUNT_SETUP_KEY``). The reset sits with the investing profile, so
    it clears what the user told the agent about investing and leaves the
    models their turns run on: wiping those fell back to a deployment default
    the user may hold no key for. Grants and the stamp are the server's, a
    record of what their account has done rather than a choice.

    Args:
        user_id: User ID
        conn: Optional existing database connection
        keep_overrides: Server-granted feature_overrides keys to preserve

    Returns:
        True if a row was deleted, False if no preferences existed
    """
    async with get_db_connection(conn) as conn, conn.transaction():
        async with conn.cursor(row_factory=dict_row) as cur:
            await lock_user_profile(cur, user_id)
            await cur.execute(
                "DELETE FROM user_preferences WHERE user_id = %s"
                " RETURNING other_preference, model_preference",
                (user_id,),
            )
            deleted = cur.rowcount > 0
            row = await cur.fetchone() if deleted else None
            other = (row or {}).get("other_preference")
            other = other if isinstance(other, dict) else {}
            model = (row or {}).get("model_preference")
            model = model if isinstance(model, dict) else {}
            overrides = other.get("feature_overrides")
            kept = {k: v for k, v in overrides.items() if k in keep_overrides} if isinstance(overrides, dict) else {}
            saved: dict[str, Any] = {k: v for k, v in other.items() if k in _KEPT_MODEL_KEYS}
            if kept:
                saved["feature_overrides"] = kept
            if other.get(ACCOUNT_SETUP_KEY) is not None:
                saved[ACCOUNT_SETUP_KEY] = other[ACCOUNT_SETUP_KEY]
            # DALTON-HOOK(data-jobs): preserve primary admin's `dalton_notify*` keys
            # alongside model settings in the same transaction.
            if preserve_dalton_notify:
                model = dict(model)
                for k, v in other.items():
                    if isinstance(k, str) and k.strip().startswith("dalton_notify"):
                        model.setdefault(k.strip(), v)
            if saved or model:
                await cur.execute(
                    "INSERT INTO user_preferences (user_id, other_preference, model_preference)"
                    " VALUES (%s, %s, %s)",
                    (user_id, Json(saved), Json(model)),
                )
            logger.info(f"[user_db] delete_user_preferences user_id={user_id} deleted={deleted}")
            return deleted


async def get_user_with_preferences(user_id: str) -> Optional[Dict[str, Any]]:
    """
    Get user with their preferences in a single query.

    Args:
        user_id: User ID

    Returns:
        Dict with 'user' and 'preferences' keys, or None if user not found
    """
    # DALTON-HOOK(team-credentials): resolve credential status (has_api_key / has_oauth_token) from holder (async, cold-start non-throwing)
    cred_user_id, cred_status_unavailable = await try_resolve_credential_holder_id_async(user_id)
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            if cred_user_id != user_id:
                await cur.execute("""
                    SELECT
                        u.user_id, u.email, u.name, u.avatar_url, u.timezone, u.locale,
                        u.onboarding_completed,
                        COALESCE(u.personalization_completed, FALSE) AS personalization_completed,
                        u.auth_provider, u.computer_choice,
                        u.created_at, u.updated_at, u.last_login_at,
                        """ + _HAS_API_KEY_CRED + """,
                        """ + _HAS_OAUTH_CRED + """,
                        p.user_preference_id, p.risk_preference, p.investment_preference,
                        p.agent_preference, p.other_preference, p.model_preference,
                        p.created_at as pref_created_at, p.updated_at as pref_updated_at
                    FROM users u
                    LEFT JOIN user_preferences p ON u.user_id = p.user_id
                    WHERE u.user_id = %s
                """, (cred_user_id, cred_user_id, user_id))
            else:
                await cur.execute("""
                    SELECT
                        u.user_id, u.email, u.name, u.avatar_url, u.timezone, u.locale,
                        u.onboarding_completed,
                        COALESCE(u.personalization_completed, FALSE) AS personalization_completed,
                        u.auth_provider, u.computer_choice,
                        u.created_at, u.updated_at, u.last_login_at,
                        """ + _gate_cols("u") + """,
                        p.user_preference_id, p.risk_preference, p.investment_preference,
                        p.agent_preference, p.other_preference, p.model_preference,
                        p.created_at as pref_created_at, p.updated_at as pref_updated_at
                    FROM users u
                    LEFT JOIN user_preferences p ON u.user_id = p.user_id
                    WHERE u.user_id = %s
                """, (user_id,))

            result = await cur.fetchone()
            if not result:
                return None

            # Split into user and preferences
            user = {
                'user_id': result['user_id'],
                'email': result['email'],
                'name': result['name'],
                'avatar_url': result['avatar_url'],
                'timezone': result['timezone'],
                'locale': result['locale'],
                'onboarding_completed': result['onboarding_completed'],
                'personalization_completed': result['personalization_completed'],
                'has_api_key': result['has_api_key'],
                'has_oauth_token': result['has_oauth_token'],
                'auth_provider': result['auth_provider'],
                'computer_choice': result['computer_choice'],
                'created_at': result['created_at'],
                'updated_at': result['updated_at'],
                'last_login_at': result['last_login_at'],
            }
            # DALTON-HOOK(team-credentials): flag unavailable team credential status on cold-start failure
            if cred_status_unavailable:
                user['credential_status_unavailable'] = True

            preferences = None
            if result['user_preference_id']:
                preferences = {
                    'user_preference_id': result['user_preference_id'],
                    'user_id': result['user_id'],
                    'risk_preference': result['risk_preference'],
                    'investment_preference': result['investment_preference'],
                    'agent_preference': result['agent_preference'],
                    'other_preference': result['other_preference'],
                    'model_preference': result['model_preference'],
                    'created_at': result['pref_created_at'],
                    'updated_at': result['pref_updated_at'],
                }

            return {'user': user, 'preferences': preferences}


# ==================== Profile for the prompt ====================
#
# Here rather than beside the prompt that reads it: every writer of these
# rows drops the cache, the profile files' saves among them, and those are
# imported by the agent package the prompt lives in.

_USER_PROFILE_TTL = 86400  # 24h, kept fresh by explicit invalidation

# Cached-shape version, part of the key so a bump retires every entry the
# previous shape wrote. Bump it whenever the dict below changes keys: a
# migration can move preference data in raw SQL, under no application write
# path, and nothing invalidates a profile cached before it ran.
_USER_PROFILE_SHAPE = 3  # DALTON-HOOK(prefs-cache-shape): see _USER_PREFS_SHAPE


def _user_profile_cache_key(user_id: str) -> str:
    return f"user_profile_prompt:v{_USER_PROFILE_SHAPE}:{user_id}"


async def get_user_profile_for_prompt(user_id: str) -> Optional[Dict[str, Any]]:
    """Fetch user profile for system prompt injection, cached in Redis for up to ``_USER_PROFILE_TTL`` seconds.

    Explicitly invalidated by ``invalidate_user_profile_cache`` on profile/preferences updates.
    Returns None on DB error; callers silently omit the profile block.
    """
    import json as _json

    cache_key = _user_profile_cache_key(user_id)
    try:
        from src.utils.cache.redis_cache import get_cache_client

        cache = get_cache_client()
        if cache.enabled and cache.client:
            try:
                cached = await cache.client.get(cache_key)
                if cached is not None:
                    return _json.loads(cached) if cached != b"null" else None
            except Exception:
                pass
    except Exception:
        cache = None

    profile = None
    try:
        result = await get_user_with_preferences(user_id)
        if result:
            user = result.get("user", {})
            preferences = result.get("preferences", {}) or {}
            profile = {
                "name": user.get("name"),
                "timezone": user.get("timezone"),
                "locale": user.get("locale"),
                "agent_preference": preferences.get("agent_preference"),
                # Only the structured keys: the free-text ones written before
                # them stay in the profile file, where the agent reads them
                # when it needs them, rather than in every turn's prompt.
                "investment_profile": structured_preferences(preferences),
            }
    except Exception as e:
        logger.warning(f"Failed to fetch user profile for {user_id}: {e}")
        return None

    if cache and cache.enabled and cache.client:
        try:
            await cache.client.set(
                cache_key,
                _json.dumps(profile) if profile else b"null",
                ex=_USER_PROFILE_TTL,
            )
        except Exception:
            pass

    return profile


async def invalidate_user_profile_cache(user_id: str) -> None:
    """Delete the cached ``get_user_profile_for_prompt`` result."""
    try:
        from src.utils.cache.redis_cache import get_cache_client

        cache = get_cache_client()
        if cache.enabled and cache.client:
            await cache.client.delete(_user_profile_cache_key(user_id))
    except Exception:
        pass


async def names_of(user_ids: list[str]) -> dict[str, Optional[str]]:
    """Display names by id, for people named as senders or starters."""
    if not user_ids:
        return {}
    async with get_db_connection() as conn, conn.cursor(row_factory=tuple_row) as cur:
        await cur.execute(
            "SELECT user_id, name FROM users WHERE user_id = ANY(%s)", (list(user_ids),)
        )
        return {r[0]: r[1] for r in await cur.fetchall()}


async def avatars_of(user_ids: list[str]) -> dict[str, Optional[str]]:
    """Avatar URLs by id, for people another service names."""
    if not user_ids:
        return {}
    async with get_db_connection() as conn, conn.cursor(row_factory=tuple_row) as cur:
        await cur.execute(
            "SELECT user_id, avatar_url FROM users WHERE user_id = ANY(%s)", (list(user_ids),)
        )
        return {r[0]: r[1] for r in await cur.fetchall()}


async def user_by_email(email: str) -> Optional[dict[str, Any]]:
    """The one person an address names; a shared workspace's holder is not
    one."""
    async with get_db_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT user_id, name, email FROM users WHERE lower(email) = lower(%s) "
            f"AND user_id NOT LIKE '{HOLDER_PREFIX}%%' ORDER BY created_at LIMIT 2",
            (email.strip(),),
        )
        rows = await cur.fetchall()
    # Two accounts under one address cannot be told apart by it.
    return dict(rows[0]) if len(rows) == 1 else None
