"""Reason codes a failed reply from the read-only Feishu mail UDS proxy may carry.

One definition shared by the proxy (``scripts/dalton/feishu_mail_uds_proxy.py``), which reports
any other backend code as ``backend_error``, and by the attachment client
(``research_image_ingest.py``). The backend codes come from the mail-token endpoint
(``src/dalton/app/market_digest_mail_router.py``, ``src/dalton/integrations/market_digest_mail.py``),
the execution check it runs (``src/dalton/database/market_digest.py``) and the personal-integration
refresh errors it passes through (``src/dalton/services/user_integrations_oauth.py``);
``tests/unit/dalton/test_market_digest_shadow_reason_codes.py`` checks those sources against this set.
Feishu error numbers and upstream HTTP statuses come through as ``feishu_<number>`` and
``http_<status>`` (``src/dalton/integrations/oauth_clients.py``) and pass by prefix instead of being listed.
"""

import re

BACKEND_ERROR_CODE = "backend_error"

FEISHU_MAIL_PROXY_REASON_CODES = frozenset(
    {
        # proxy
        "attachment_download_failed",
        "attachment_download_url_missing",
        "epoch_check_failed",
        "feishu_upstream_error",
        "integration_epoch_revoked",
        "invalid_params",
        "invalid_request",
        "invalid_session_secret",
        "mail_token_exchange_unconfigured",
        "mailbox_not_allowed",
        "mailbox_override_forbidden",
        "missing_attachment_ids",
        "rate_limited",
        "readonly_proxy_forbidden",
        "token_refresh_failed",
        "token_unavailable",
        BACKEND_ERROR_CODE,
        # mail-token endpoint
        "bridge_not_configured",
        "feishu_app_not_configured",
        "feishu_mail_auth_unavailable",
        "invalid_bridge_token",
        "invalid_mail_exchange_handle",
        "mail_exchange_handle_expired",
        "mode_forbids_tenant_token",
        "mode_forbids_user_token",
        "not_allowed",
        "public_mailbox_not_configured",
        # execution check
        "execution_not_running",
        "invalid_execution",
        "invalid_period",
        "not_automation_run",
        "owner_mismatch",
        "profile_invalid",
        "profile_mismatch",
        "run_mismatch",
        "thread_mismatch",
        "workspace_mismatch",
        # personal-integration errors
        "account_switch_confirmation_required",
        "account_switch_state_changed",
        "auth_mode_mismatch",
        "connection_disconnected_during_callback",
        "disconnect_cleanup_in_progress",
        "exchange_lease_expired",
        "feishu_identity_mismatch",
        "feishu_mail_send_not_enabled",
        "google_account_already_connected",
        "integration_error",
        "integration_not_connected",
        "integration_revoked",
        "invalid_auth_mode",
        "invalid_or_expired_confirmation",
        "invalid_or_expired_state",
        "invalid_scope_request",
        "member_access_revoked",
        "missing_refresh_token",
        "missing_refresh_token_on_client_rotation",
        "missing_required_scopes",
        "needs_reauth",
        "oauth_client_changed",
        "oauth_client_rotated",
        "personal_integrations_not_ready",
        "previous_refresh_crashed",
        "refresh_ambiguous",
        "refresh_ambiguous_expired",
        "refresh_in_progress",
        "refresh_timeout_after_expiry",
        "revoke_in_progress",
        "session_invalid",
        "session_user_mismatch",
        "team_membership_revoked",
        "tracker_calendar_write_not_allowed",
        "tracker_calendar_write_owner_only",
        "unexpected_write_scopes",
        "unsupported_integration",
        "unsupported_provider",
        "upstream_transient_error",
        # OAuth upstream errors (``src/dalton/integrations/oauth_clients.py``)
        "invalid_grant",
        "malformed_response",
        "malformed_token_response",
        "missing_access_token",
        "missing_open_id",
    }
)

_NUMBERED_CODE_RE = re.compile(r"feishu_[0-9]{1,12}|http_[0-9]{3}")


def is_proxy_reason_code(code: object) -> bool:
    """Whether a failed proxy reply may carry ``code`` as is."""
    return isinstance(code, str) and (code in FEISHU_MAIL_PROXY_REASON_CODES or bool(_NUMBERED_CODE_RE.fullmatch(code)))
