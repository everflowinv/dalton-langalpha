"""Research host caller-token check delegates to the shared backend verifier."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from unittest.mock import create_autospec

import pytest

from src.dalton import access_tiers
from src.dalton.research_host.auth import CallerIdentity, resolve_verified_caller_identity
from src.dalton.sandbox_caller_identity import sign_caller_token

SECRET = "host-admin-secret"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _hand_signed(payload_json: str, *, secret: str = SECRET, info: bytes = b"dalton-bridge-caller-v1") -> str:
    prk = hmac.new(b"\x00" * 32, secret.encode("utf-8"), hashlib.sha256).digest()
    key = hmac.new(prk, info + b"\x01", hashlib.sha256).digest()
    payload_b64 = _b64(payload_json.encode("utf-8"))
    sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64(sig)}"


def _claims(**extra: object) -> dict[str, object]:
    return {"user": "u-1", "workspace": "ws-1", "thread": "th-1", "tier": "internal", **extra}


async def _verify(
    token: str,
    *,
    admin_secrets: tuple[str, ...],
    now: float | None = None,
) -> CallerIdentity:
    return await resolve_verified_caller_identity(
        headers={"x-dalton-caller-scope": "per-request", "x-dalton-caller-token": token},
        admin_secrets=admin_secrets,
        now=now,
    )


@pytest.mark.asyncio
async def test_token_from_real_issuer_is_verified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )
    tok = sign_caller_token(
        {**_claims(), "run_origin": "automation"}, exp=time.time() + 600, admin_token=SECRET
    )
    assert tok is not None
    ident = await _verify(tok, admin_secrets=("other-secret", SECRET))
    assert ident.verified is True
    assert (ident.user, ident.workspace, ident.thread) == ("u-1", "ws-1", "th-1")
    assert ident.run_origin == "automation"
    assert ident.tier == "internal"


@pytest.mark.asyncio
async def test_bad_signature_is_anonymous() -> None:
    tok = sign_caller_token(_claims(), exp=time.time() + 600, admin_token=SECRET)
    assert tok is not None
    payload_b64, sig_b64 = tok.split(".")
    flipped = ("A" if sig_b64[0] != "A" else "B") + sig_b64[1:]
    assert (await _verify(f"{payload_b64}.{flipped}", admin_secrets=(SECRET,))).verified is False


@pytest.mark.asyncio
async def test_wrong_secret_is_anonymous() -> None:
    tok = sign_caller_token(_claims(), exp=time.time() + 600, admin_token="someone-else")
    assert tok is not None
    assert (await _verify(tok, admin_secrets=(SECRET,))).verified is False


@pytest.mark.asyncio
async def test_wrong_derivation_is_anonymous() -> None:
    payload = json.dumps({**_claims(), "exp": int(time.time()) + 600})
    tok = _hand_signed(payload, info=b"some-other-purpose-v1")
    assert (await _verify(tok, admin_secrets=(SECRET,))).verified is False


@pytest.mark.asyncio
async def test_expired_token_is_anonymous(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        access_tiers,
        "get_user_tier",
        create_autospec(access_tiers.get_user_tier, return_value="internal"),
    )
    tok = sign_caller_token(_claims(), exp=1000, admin_token=SECRET)
    assert tok is not None
    assert (await _verify(tok, admin_secrets=(SECRET,), now=1001)).verified is False
    assert (await _verify(tok, admin_secrets=(SECRET,), now=1000)).verified is True


@pytest.mark.asyncio
@pytest.mark.parametrize("exp_literal", ["Infinity", "NaN", "-Infinity", '"9999999999"', "true", "null"])
async def test_non_finite_or_non_numeric_expiry_is_anonymous(exp_literal: str) -> None:
    body = json.dumps(_claims())[:-1] + f', "exp": {exp_literal}}}'
    tok = _hand_signed(body)
    assert (await _verify(tok, admin_secrets=(SECRET,))).verified is False


@pytest.mark.asyncio
async def test_malformed_framing_is_anonymous() -> None:
    tok = sign_caller_token(_claims(), exp=time.time() + 600, admin_token=SECRET)
    assert tok is not None
    payload_b64, sig_b64 = tok.split(".")
    for bad in (f"{tok}.extra", f"{payload_b64}.{sig_b64}=", "", "no-dot", "非ASCII.c2ln"):
        assert (await _verify(bad, admin_secrets=(SECRET,))).verified is False


def test_default_signing_and_verification_prefer_research_admin_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.sandbox_caller_identity import verify_caller_token

    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "research-primary-secret")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "legacy-bridge-secret")
    tok = sign_caller_token(_claims(), exp=time.time() + 600)
    assert tok is not None
    assert verify_caller_token(tok, admin_token="research-primary-secret") is not None
    assert verify_caller_token(tok, admin_token="legacy-bridge-secret") is None
    assert verify_caller_token(tok) is not None
