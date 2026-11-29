"""Backend mail-bundle builder, HKDF exchange handle, and token exchange for market-digest (§4.1(2), §7.4).

Supports independent configuration of production and shadow mail sources across all 7
``DALTON_MAIL_INGEST_BACKEND`` modes while defaulting to ``legacy_gws`` (legacy 2-key prepare).
Never logs tokens, secrets, or mail bodies.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import json
import logging
import time
from typing import Any

from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.market_digest import (
    authorize_market_digest_execution,
    bind_market_digest_execution_epoch,
    get_market_digest_execution_epoch_binding,
)
from src.dalton.database.user_integrations import IntegrationStatus
from src.dalton.integrations.constants import FEISHU_MAIL_READONLY_SCOPES
from src.dalton.integrations.feishu_mail import (
    FeishuPublicMailboxClientProtocol,
    get_feishu_public_mailbox_client,
)
from src.dalton.services.user_integrations_oauth import (
    PersonalIntegrationError,
    ensure_fresh_access_token,
)
from src.dalton.settings import (
    get_dalton_bridge_admin_token,
    get_dalton_mail_ingest_backend,
    get_feishu_public_mailbox_id,
    get_market_digest_owner_user_id,
)

logger = logging.getLogger(__name__)

_HKDF_INFO = b"dalton-md-mail-exchange-v1"
_HANDLE_TTL_SECONDS = 7500
_MIN_TOKEN_REMAINING_SECONDS = 1800


@dataclass(frozen=True, slots=True)
class MailIngestModeSpec:
    """Resolved production/shadow source and token mode for one ``DALTON_MAIL_INGEST_BACKEND``."""

    ingest_backend: str
    mode: str  # "dual_feishu" | "user_only" | "public_only"
    run_mode: str  # "shadow" | "production"
    production_source: str
    shadow_source: str | None

    @property
    def uses_user_mailbox(self) -> bool:
        return self.mode in ("dual_feishu", "user_only")

    @property
    def uses_public_mailbox(self) -> bool:
        return self.mode in ("dual_feishu", "public_only")


MAIL_INGEST_BACKEND_SPECS: Mapping[str, MailIngestModeSpec] = {
    "shadow_compare": MailIngestModeSpec(
        ingest_backend="shadow_compare",
        mode="dual_feishu",
        run_mode="shadow",
        production_source="legacy_gws",
        shadow_source="dual_feishu",
    ),
    "shadow_compare_user_only": MailIngestModeSpec(
        ingest_backend="shadow_compare_user_only",
        mode="user_only",
        run_mode="shadow",
        production_source="legacy_gws",
        shadow_source="user_only",
    ),
    "feishu_user_only": MailIngestModeSpec(
        ingest_backend="feishu_user_only",
        mode="user_only",
        run_mode="production",
        production_source="feishu_user_only",
        shadow_source=None,
    ),
    "feishu_user_prod_plus_public_shadow": MailIngestModeSpec(
        ingest_backend="feishu_user_prod_plus_public_shadow",
        mode="dual_feishu",
        run_mode="shadow",
        production_source="feishu_user_only",
        shadow_source="public_only",
    ),
    "feishu_mail": MailIngestModeSpec(
        ingest_backend="feishu_mail",
        mode="dual_feishu",
        run_mode="production",
        production_source="feishu_mail",
        shadow_source=None,
    ),
    "legacy_gws_plus_feishu_public": MailIngestModeSpec(
        ingest_backend="legacy_gws_plus_feishu_public",
        mode="public_only",
        run_mode="production",
        production_source="legacy_gws_plus_feishu_public",
        shadow_source=None,
    ),
}


class MailExchangeError(RuntimeError):
    """Structured error for market-digest mail bundle / token exchange."""

    def __init__(self, code: str, message: str, *, status_code: int = 403) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)


def _binding_uses_user_mailbox(binding: Mapping[str, Any]) -> bool:
    mode = str(binding.get("mode") or "").strip()
    try:
        epoch = int(binding.get("bound_auth_epoch") or 0)
    except (TypeError, ValueError):
        epoch = 0
    return mode in ("dual_feishu", "user_only") or epoch > 0


def _derive_hkdf_sha256_subkey(secret: str, *, info: bytes = _HKDF_INFO, length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256 using Python stdlib only."""
    ikm = secret.encode("utf-8")
    # Extract: PRK = HMAC-SHA256(salt=0x00*32, IKM)
    prk = hmac.new(b"\x00" * 32, ikm, hashlib.sha256).digest()
    # Expand
    okm = bytearray()
    prev = b""
    counter = 1
    while len(okm) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(prev)
        counter += 1
    return bytes(okm[:length])


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("empty base64url segment")
    pad = "=" * ((-len(cleaned)) % 4)
    return base64.urlsafe_b64decode((cleaned + pad).encode("ascii"))


def sign_mail_exchange_handle(
    payload: Mapping[str, Any],
    *,
    admin_token: str | None = None,
) -> str:
    """Sign a short-lived ``mail_exchange_handle`` with HKDF-derived HMAC-SHA256 (§4.1(2) item 2)."""
    secret = (admin_token if admin_token is not None else get_dalton_bridge_admin_token()).strip()
    if not secret:
        raise MailExchangeError(
            "bridge_not_configured",
            "DALTON_BRIDGE_ADMIN_TOKEN is not configured.",
            status_code=503,
        )
    subkey = _derive_hkdf_sha256_subkey(secret)
    body_b64 = _b64url_encode(
        json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
    )
    sig = hmac.new(subkey, body_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{body_b64}.{_b64url_encode(sig)}"


def verify_mail_exchange_handle(
    token: str,
    *,
    admin_token: str | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Verify signature, expiry, and required claims of ``mail_exchange_handle``."""
    secret = (admin_token if admin_token is not None else get_dalton_bridge_admin_token()).strip()
    if not secret:
        raise MailExchangeError(
            "bridge_not_configured",
            "DALTON_BRIDGE_ADMIN_TOKEN is not configured.",
            status_code=503,
        )
    raw = str(token or "").strip()
    parts = raw.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Malformed mail_exchange_handle.",
            status_code=401,
        )
    body_b64, sig_b64 = parts
    subkey = _derive_hkdf_sha256_subkey(secret)
    expected_sig = hmac.new(subkey, body_b64.encode("ascii"), hashlib.sha256).digest()
    try:
        actual_sig = _b64url_decode(sig_b64)
    except Exception:
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Invalid mail_exchange_handle signature encoding.",
            status_code=401,
        ) from None
    if not hmac.compare_digest(expected_sig, actual_sig):
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Invalid mail_exchange_handle signature.",
            status_code=401,
        )
    try:
        claims = json.loads(_b64url_decode(body_b64).decode("utf-8"))
    except Exception:
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Invalid mail_exchange_handle payload.",
            status_code=401,
        ) from None
    if not isinstance(claims, dict):
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Invalid mail_exchange_handle payload object.",
            status_code=401,
        )
    exp = claims.get("exp")
    ref_now = time.time() if now_ts is None else float(now_ts)
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or float(exp) <= ref_now:
        raise MailExchangeError(
            "mail_exchange_handle_expired",
            "mail_exchange_handle has expired.",
            status_code=401,
        )
    mode = claims.get("mode")
    run_mode = claims.get("run_mode")
    if mode not in ("dual_feishu", "user_only", "public_only"):
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Unsupported mode in mail_exchange_handle.",
            status_code=401,
        )
    if run_mode not in ("shadow", "production"):
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Unsupported run_mode in mail_exchange_handle.",
            status_code=401,
        )
    required_str_keys = (
        "user_id",
        "workspace_id",
        "thread_id",
        "run_id",
        "automation_id",
        "execution_id",
        "period",
    )
    for key in required_str_keys:
        if not isinstance(claims.get(key), str) or not claims[key].strip():
            raise MailExchangeError(
                "invalid_mail_exchange_handle",
                f"Missing required claim {key} in mail_exchange_handle.",
                status_code=401,
            )
    if claims["period"] not in ("AM", "PM"):
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Invalid period in mail_exchange_handle.",
            status_code=401,
        )
    bound_epoch = claims.get("bound_auth_epoch")
    bound_acct = claims.get("bound_provider_account_id")
    if not isinstance(bound_epoch, int) or isinstance(bound_epoch, bool) or bound_epoch < 0:
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Invalid bound_auth_epoch in mail_exchange_handle.",
            status_code=401,
        )
    if not isinstance(bound_acct, str):
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "Invalid bound_provider_account_id in mail_exchange_handle.",
            status_code=401,
        )
    if mode in ("dual_feishu", "user_only") and (bound_epoch <= 0 or not bound_acct.strip()):
        raise MailExchangeError(
            "invalid_mail_exchange_handle",
            "User-mailbox handle must bind provider_account_id and auth_epoch.",
            status_code=401,
        )
    return claims


async def verify_bound_feishu_mail_epoch(
    *,
    user_id: str,
    bound_provider_account_id: str,
    bound_auth_epoch: int,
) -> Any:
    """Verify owner's ``('feishu', 'mail')`` row still matches ``(provider_account_id, auth_epoch)``."""
    owner = get_market_digest_owner_user_id()
    if owner is None or user_id.strip().lower() != owner:
        raise MailExchangeError(
            "integration_epoch_revoked",
            "Market-digest owner does not match configured owner.",
            status_code=403,
        )
    if await integrations_db.is_integration_epoch_revoked(
        user_id, "feishu", "mail", int(bound_auth_epoch)
    ):
        raise MailExchangeError(
            "integration_epoch_revoked",
            "Feishu mail authorization epoch has been revoked.",
            status_code=403,
        )
    row = await integrations_db.get_connection(
        user_id, "feishu", "mail", decrypt_tokens=False
    )
    if (
        row is None
        or row.status != IntegrationStatus.CONNECTED
        or row.provider_account_id != bound_provider_account_id
        or int(row.auth_epoch) != int(bound_auth_epoch)
    ):
        raise MailExchangeError(
            "integration_epoch_revoked",
            "Feishu mail connection is disconnected or rotated to a new auth epoch.",
            status_code=403,
        )
    return row


async def verify_execution_bound_epoch_if_applicable(
    *,
    execution_id: str,
    user_id: str,
    snapshot_mail_binding: Mapping[str, Any] | None = None,
) -> None:
    """Re-verify the persisted original account & auth epoch on prepare finish, retry & read (§4.1(2) item 5).

    Reads the durable binding from ``dalton_market_digest_epoch_bindings`` (never worker memory)
    and enforces it for BOTH production and shadow modes whenever a user mailbox is involved —
    including when ``DALTON_MAIL_INGEST_BACKEND`` has fallen back to ``legacy_gws`` but the
    reused/read snapshot itself carries a Feishu personal-mailbox binding.
    Missing or mismatched bindings are rejected fail-closed.
    """
    persisted = await get_market_digest_execution_epoch_binding(execution_id)
    backend = get_dalton_mail_ingest_backend()
    spec = MAIL_INGEST_BACKEND_SPECS.get(backend)
    snap_uses_user = (
        isinstance(snapshot_mail_binding, Mapping)
        and _binding_uses_user_mailbox(snapshot_mail_binding)
    )

    if persisted is None:
        if (spec is not None and spec.uses_user_mailbox) or snap_uses_user:
            raise MailExchangeError(
                "integration_epoch_revoked",
                "Missing persistent Feishu mail epoch binding for this execution.",
                status_code=403,
            )
        return

    bound_uid = str(persisted.get("user_id") or "").strip().lower()
    if bound_uid != user_id.strip().lower():
        raise MailExchangeError(
            "integration_epoch_revoked",
            "Execution user does not match persisted Feishu mail owner binding.",
            status_code=403,
        )

    if _binding_uses_user_mailbox(persisted):
        bound_acct = str(persisted.get("bound_provider_account_id") or "").strip()
        try:
            bound_epoch = int(persisted.get("bound_auth_epoch") or 0)
        except (TypeError, ValueError):
            bound_epoch = 0
        if not bound_acct or bound_epoch <= 0:
            raise MailExchangeError(
                "integration_epoch_revoked",
                "Persisted Feishu mail epoch binding is incomplete.",
                status_code=403,
            )
        if snap_uses_user and isinstance(snapshot_mail_binding, Mapping):
            snap_acct = str(snapshot_mail_binding.get("bound_provider_account_id") or "").strip()
            try:
                snap_epoch = int(snapshot_mail_binding.get("bound_auth_epoch") or 0)
            except (TypeError, ValueError):
                snap_epoch = 0
            if not snap_acct or snap_epoch <= 0 or snap_acct != bound_acct or snap_epoch != bound_epoch:
                raise MailExchangeError(
                    "integration_epoch_revoked",
                    "Snapshot Feishu mail binding does not match this execution's original binding.",
                    status_code=403,
                )
        await verify_bound_feishu_mail_epoch(
            user_id=user_id,
            bound_provider_account_id=bound_acct,
            bound_auth_epoch=bound_epoch,
        )
    elif (spec is not None and spec.uses_user_mailbox) or snap_uses_user:
        raise MailExchangeError(
            "integration_epoch_revoked",
            "Persisted execution binding does not authorize user-mailbox access.",
            status_code=403,
        )


async def build_market_digest_mail_bundle(
    *,
    identity: Mapping[str, str],
    period: str,
    public_client: FeishuPublicMailboxClientProtocol | None = None,
    feishu_oauth_client: Any = None,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Build the ``schema_version: 2`` ``mail_bundle`` for ``prepare``, or ``None`` for ``legacy_gws``.

    Pre-refreshes user and/or tenant tokens per §4.1(2) item 2 so each active token starts
    with at least 1,800 seconds remaining lifetime, and signs ``mail_exchange_handle``.
    """
    ingest_backend = get_dalton_mail_ingest_backend()
    if ingest_backend == "legacy_gws":
        return None
    spec = MAIL_INGEST_BACKEND_SPECS[ingest_backend]

    owner = get_market_digest_owner_user_id()
    user_id = str(identity["user_id"]).strip()
    if owner is None or user_id.lower() != owner:
        raise MailExchangeError(
            "not_allowed",
            "Market-digest owner mismatch.",
            status_code=403,
        )

    user_mailbox_payload: dict[str, Any] | None = None
    public_mailbox_payload: dict[str, Any] | None = None
    bound_provider_account_id = ""
    bound_auth_epoch = 0

    if spec.uses_user_mailbox:
        try:
            fresh = await ensure_fresh_access_token(
                user_id,
                "feishu",
                "mail",
                min_remaining_seconds=_MIN_TOKEN_REMAINING_SECONDS,
                required_scopes=FEISHU_MAIL_READONLY_SCOPES,
                feishu_client=feishu_oauth_client,
            )
        except PersonalIntegrationError as exc:
            raise MailExchangeError(
                exc.code or "feishu_mail_auth_unavailable",
                "Feishu personal mail authorization is not ready.",
                status_code=403,
            ) from None
        if await integrations_db.is_integration_epoch_revoked(
            user_id, "feishu", "mail", int(fresh.auth_epoch)
        ):
            raise MailExchangeError(
                "integration_epoch_revoked",
                "Feishu personal mail epoch is revoked.",
                status_code=403,
            )
        bound_provider_account_id = str(fresh.provider_account_id)
        bound_auth_epoch = int(fresh.auth_epoch)
        exp_ts = (
            int(fresh.expires_at.timestamp())
            if fresh.expires_at is not None
            else int((now_ts if now_ts is not None else time.time()) + 7200)
        )
        user_mailbox_payload = {
            "access_token": fresh.access_token,
            "expires_at": exp_ts,
            "mailbox_id": "me",
            "auth_epoch": bound_auth_epoch,
            "token_generation": int(fresh.token_generation),
            "provider_account_id": bound_provider_account_id,
        }

    if spec.uses_public_mailbox:
        pub = public_client if public_client is not None else get_feishu_public_mailbox_client()
        mailbox_id = pub.mailbox_id
        tenant_tok = await pub.get_tenant_access_token(
            min_remaining_seconds=_MIN_TOKEN_REMAINING_SECONDS,
        )
        public_mailbox_payload = {
            "tenant_access_token": tenant_tok.access_token,
            "expires_at": int(tenant_tok.expires_at.timestamp()),
            "mailbox_id": mailbox_id,
        }

    # Immutably bind this execution's original account & auth epoch in DB.
    # Retrying `prepare` MUST NEVER overwrite an existing binding; if the original
    # binding differs from the current account/epoch or has been revoked, refuse.
    execution_id = str(identity["automation_execution_id"])
    persisted = await bind_market_digest_execution_epoch(
        execution_id=execution_id,
        user_id=user_id,
        ingest_backend=spec.ingest_backend,
        mode=spec.mode,
        run_mode=spec.run_mode,
        bound_provider_account_id=bound_provider_account_id,
        bound_auth_epoch=bound_auth_epoch,
    )
    persisted_uid = str(persisted.get("user_id") or "").strip().lower()
    if persisted_uid != user_id.lower():
        raise MailExchangeError(
            "integration_epoch_revoked",
            "Existing execution binding belongs to a different owner.",
            status_code=403,
        )
    if _binding_uses_user_mailbox(persisted):
        orig_acct = str(persisted.get("bound_provider_account_id") or "").strip()
        orig_epoch = int(persisted.get("bound_auth_epoch") or 0)
        if (
            not spec.uses_user_mailbox
            or orig_acct != bound_provider_account_id
            or orig_epoch != bound_auth_epoch
        ):
            raise MailExchangeError(
                "integration_epoch_revoked",
                "Feishu mail account or auth epoch changed since this execution was first bound.",
                status_code=403,
            )
        await verify_bound_feishu_mail_epoch(
            user_id=user_id,
            bound_provider_account_id=orig_acct,
            bound_auth_epoch=orig_epoch,
        )
    elif spec.uses_user_mailbox:
        raise MailExchangeError(
            "integration_epoch_revoked",
            "Execution was originally bound without a personal Feishu mail epoch.",
            status_code=403,
        )

    ref_now = int(time.time() if now_ts is None else now_ts)
    handle_claims = {
        "mode": spec.mode,
        "run_mode": spec.run_mode,
        "ingest_backend": spec.ingest_backend,
        "user_id": user_id,
        "workspace_id": str(identity["workspace_id"]),
        "thread_id": str(identity["thread_id"]),
        "run_id": str(identity["run_id"]),
        "automation_id": str(identity["turn_origin_automation_id"]),
        "execution_id": execution_id,
        "period": period,
        "bound_provider_account_id": bound_provider_account_id,
        "bound_auth_epoch": bound_auth_epoch,
        "iat": ref_now,
        "exp": ref_now + _HANDLE_TTL_SECONDS,
    }
    handle = sign_mail_exchange_handle(handle_claims)
    return {
        "mode": spec.mode,
        "run_mode": spec.run_mode,
        "production_source": spec.production_source,
        "shadow_source": spec.shadow_source,
        "ingest_backend": spec.ingest_backend,
        "mail_exchange_handle": handle,
        "user_mailbox": user_mailbox_payload,
        "public_mailbox": public_mailbox_payload,
    }


async def exchange_market_digest_mail_token(
    *,
    mail_exchange_handle: str,
    refresh_user: bool = False,
    refresh_tenant: bool = False,
    check_only: bool = False,
    seen_auth_epoch: int | None = None,
    seen_token_generation: int | None = None,
    public_client: FeishuPublicMailboxClientProtocol | None = None,
    feishu_oauth_client: Any = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Core logic for ``POST /api/v1/dalton/internal/market-digest/mail-token`` (§4.1(2) item 3)."""
    claims = verify_mail_exchange_handle(mail_exchange_handle, now_ts=now_ts)
    mode = str(claims["mode"])
    user_id = str(claims["user_id"])
    bound_acct = str(claims["bound_provider_account_id"])
    bound_epoch = int(claims["bound_auth_epoch"])

    # Step 2: real-time check that the 6-tuple execution is still running
    authorized = await authorize_market_digest_execution(
        user_id=user_id,
        workspace_id=str(claims["workspace_id"]),
        thread_id=str(claims["thread_id"]),
        run_id=str(claims["run_id"]),
        automation_id=str(claims["automation_id"]),
        execution_id=str(claims["execution_id"]),
        period=str(claims["period"]),
    )
    if not isinstance(authorized, Mapping) or authorized.get("ok") is not True:
        code = (
            str(authorized.get("code") or "execution_not_running")
            if isinstance(authorized, Mapping)
            else "execution_not_running"
        )
        raise MailExchangeError(
            code,
            "Market-digest automation execution is no longer running.",
            status_code=403,
        )

    # Step 3: validate mailbox requirements per mode
    conn_row = None
    if mode in ("dual_feishu", "user_only"):
        if seen_auth_epoch is not None and int(seen_auth_epoch) != bound_epoch:
            raise MailExchangeError(
                "integration_epoch_revoked",
                "Reported auth_epoch does not match handle bound_auth_epoch.",
                status_code=403,
            )
        conn_row = await verify_bound_feishu_mail_epoch(
            user_id=user_id,
            bound_provider_account_id=bound_acct,
            bound_auth_epoch=bound_epoch,
        )

    if mode in ("dual_feishu", "public_only"):
        pub_id = get_feishu_public_mailbox_id()
        if not pub_id or "@" not in pub_id:
            raise MailExchangeError(
                "public_mailbox_not_configured",
                "DALTON_FEISHU_PUBLIC_MAILBOX_ID is not configured.",
                status_code=503,
            )

    if check_only:
        return {
            "ok": True,
            "epoch_valid": True,
            "mode": mode,
            "bound_auth_epoch": bound_epoch,
        }

    # Step 4: independent token refreshes per real expires_at
    if refresh_user and mode == "public_only":
        raise MailExchangeError(
            "mode_forbids_user_token",
            "public_only mode does not issue user_access_token.",
            status_code=403,
        )
    if refresh_tenant and mode == "user_only":
        raise MailExchangeError(
            "mode_forbids_tenant_token",
            "user_only mode does not issue tenant_access_token.",
            status_code=403,
        )

    resp: dict[str, Any] = {
        "ok": True,
        "epoch_valid": True,
        "mode": mode,
        "bound_auth_epoch": bound_epoch,
    }

    if refresh_user:
        force_user_refresh = bool(
            seen_token_generation is not None
            and conn_row is not None
            and int(conn_row.token_generation) <= int(seen_token_generation)
        )
        try:
            fresh = await ensure_fresh_access_token(
                user_id,
                "feishu",
                "mail",
                min_remaining_seconds=_MIN_TOKEN_REMAINING_SECONDS,
                force_refresh=force_user_refresh,
                required_scopes=FEISHU_MAIL_READONLY_SCOPES,
                feishu_client=feishu_oauth_client,
            )
        except PersonalIntegrationError as exc:
            raise MailExchangeError(
                exc.code or "integration_epoch_revoked",
                "Feishu personal mail token refresh failed.",
                status_code=403,
            ) from None
        if (
            fresh.provider_account_id != bound_acct
            or int(fresh.auth_epoch) != bound_epoch
            or await integrations_db.is_integration_epoch_revoked(
                user_id, "feishu", "mail", bound_epoch
            )
        ):
            raise MailExchangeError(
                "integration_epoch_revoked",
                "Feishu personal mail epoch changed during refresh.",
                status_code=403,
            )
        exp_ts = (
            int(fresh.expires_at.timestamp())
            if fresh.expires_at is not None
            else int(datetime.now(UTC).timestamp()) + 7200
        )
        resp["user_mailbox"] = {
            "access_token": fresh.access_token,
            "expires_at": exp_ts,
            "mailbox_id": "me",
            "auth_epoch": int(fresh.auth_epoch),
            "token_generation": int(fresh.token_generation),
        }

    if refresh_tenant:
        pub = public_client if public_client is not None else get_feishu_public_mailbox_client()
        mailbox_id = pub.mailbox_id
        # Parent only asks for refresh_tenant when expires_at - now < 300s (or on 401/99991663),
        # well inside Feishu's < 1,800s renewal window; force_refresh bypasses local cache so we
        # obtain the fresh 7,200s token and exact expires_at from Feishu.
        tenant_tok = await pub.get_tenant_access_token(
            min_remaining_seconds=_MIN_TOKEN_REMAINING_SECONDS,
            force_refresh=True,
        )
        resp["public_mailbox"] = {
            "tenant_access_token": tenant_tok.access_token,
            "expires_at": int(tenant_tok.expires_at.timestamp()),
            "mailbox_id": mailbox_id,
        }

    return resp
