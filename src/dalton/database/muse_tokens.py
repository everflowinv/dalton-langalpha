"""Atomic conditional invalidation query for Muse API keys (`user_oauth_tokens`)."""

from __future__ import annotations

from src.server.database.oauth_tokens import get_encryption_key
from src.server.database.pool import get_db_connection

_MARK_MUSE_KEY_INVALID_SQL = """
UPDATE user_oauth_tokens
   SET account_id = 'muse-api-key:invalid', updated_at = NOW()
 WHERE user_id = %s AND provider = 'muse-oauth'
   AND pgp_sym_decrypt(access_token, %s) = %s
"""

_MARK_MUSE_KEY_BANNED_SQL = """
UPDATE user_oauth_tokens
   SET account_id = 'muse-api-key:invalid', updated_at = NOW(),
       needs_reauth_at = NOW(), last_error_code = %s
 WHERE user_id = %s AND provider = 'muse-oauth'
   AND pgp_sym_decrypt(access_token, %s) = %s
"""


async def mark_muse_key_invalid_if_current(
    cred_user_id: str,
    failed_api_key: str,
    *,
    mark_needs_reauth: bool = False,
    error_code: str | None = None,
) -> bool:
    """Atomically invalidate the Muse key only if `access_token` matches `failed_api_key`.

    401 calls keep the default ``mark_needs_reauth=False`` (only ``account_id`` and
    ``updated_at`` are updated). 403 account-ban calls pass ``mark_needs_reauth=True``
    to also set ``needs_reauth_at = NOW()`` and ``last_error_code``.
    """
    enc_key = get_encryption_key()
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            if mark_needs_reauth:
                eff_code = str(error_code or "client_attestation_denied").strip() or "client_attestation_denied"
                await cur.execute(
                    _MARK_MUSE_KEY_BANNED_SQL,
                    (eff_code, cred_user_id, enc_key, failed_api_key),
                )
            else:
                await cur.execute(
                    _MARK_MUSE_KEY_INVALID_SQL,
                    (cred_user_id, enc_key, failed_api_key),
                )
            return cur.rowcount == 1
