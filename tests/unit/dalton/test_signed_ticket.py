"""Shared signed-ticket core and the three ticket sites built on it."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid

import pytest
from fastapi import HTTPException

from src.dalton import chat_upload_storage as storage
from src.dalton import download_ticket, signed_ticket
from src.dalton.services import chat_uploads, transcriptions

NOW = 1_700_000_000
KEY = b"k" * 32


def _legacy_sign(payload: dict, key: bytes) -> str:
    """The hand-written encoding all three sites used before the shared module."""
    body = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
    ).rstrip(b"=").decode()
    sig = hmac.new(key, body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


def _claims(token: str) -> dict:
    return json.loads(signed_ticket.b64url_decode(token.split(".")[0]))


def _resign(token: str, key: bytes, **changes) -> str:
    claims = {**_claims(token), **changes}
    purpose = claims.pop("typ")
    return signed_ticket.sign(claims, key=key, purpose=purpose)


# ---------------------------------------------------------------------------
# Core module
# ---------------------------------------------------------------------------


def test_core_format_is_byte_identical_to_legacy_tickets() -> None:
    payload = {"v": 1, "uid": "ü", "exp": NOW + 60}
    token = signed_ticket.sign(payload, key=KEY, purpose="p")
    assert token == _legacy_sign({**payload, "typ": "p"}, KEY)
    assert signed_ticket.verify(_legacy_sign({**payload, "typ": "p"}, KEY), key=KEY, purpose="p", now=NOW)


def test_core_valid_tampered_expired_purpose_secret() -> None:
    token = signed_ticket.sign({"exp": NOW + 60, "a": 1}, key=KEY, purpose="p")
    assert signed_ticket.verify(token, key=KEY, purpose="p", now=NOW + 59) == {
        "exp": NOW + 60,
        "a": 1,
        "typ": "p",
    }
    body, sig = token.split(".")
    forged_body = signed_ticket.b64url_encode(json.dumps({"exp": NOW + 60, "a": 2, "typ": "p"}).encode())
    flipped_sig = ("A" if sig[0] != "A" else "B") + sig[1:]
    for bad in (f"{forged_body}.{sig}", f"{body}.{flipped_sig}", "x", "a.b.c", f"{body}.", f"{body}=.{sig}"):
        assert signed_ticket.verify(bad, key=KEY, purpose="p", now=NOW) is None
    assert signed_ticket.verify(token, key=KEY, purpose="p", now=NOW + 60) is None
    assert signed_ticket.verify(token, key=KEY, purpose="p", now=NOW + 60, grace_s=1)
    assert signed_ticket.verify(token, key=KEY, purpose="q", now=NOW) is None
    assert signed_ticket.verify(token, key=b"other" * 8, purpose="p", now=NOW) is None


@pytest.mark.parametrize("exp", [float("inf"), float("nan"), float(NOW + 60), True, "9999999999", None])
def test_core_rejects_non_integer_expiry(exp) -> None:
    token = signed_ticket.sign({"exp": exp}, key=KEY, purpose="p")
    assert signed_ticket.verify(token, key=KEY, purpose="p", now=NOW) is None


@pytest.mark.parametrize("bad", ["中文.abc", "abc.中文", "a+b.abc", "abc.a/b", "abc.a", ""])
def test_core_strict_base64url(bad: str) -> None:
    assert signed_ticket.verify(bad, key=KEY, purpose="p", now=NOW) is None


def test_peek_purpose() -> None:
    token = signed_ticket.sign({"exp": NOW}, key=KEY, purpose="p")
    assert signed_ticket.peek_purpose(token) == "p"
    assert signed_ticket.peek_purpose("a.b.c") is None
    assert signed_ticket.peek_purpose(None) is None


# ---------------------------------------------------------------------------
# Sites: each mints with its own key and purpose
# ---------------------------------------------------------------------------


@pytest.fixture
def secrets_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in (
        "DALTON_CHAT_UPLOAD_SIGNING_SECRET",
        "BYOK_ENCRYPTION_KEY",
        "DALTON_BRIDGE_ADMIN_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("JWT_SIGNING_SECRET", "j" * 40)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "internal-secret-0123456789abcdef")
    monkeypatch.setenv("DALTON_TRANSCRIPTION_TICKET_SECRET", "asr-secret-0123456789abcdef")
    return monkeypatch


def _download(now: int = NOW) -> str:
    tok = download_ticket.issue_download_ticket(
        user_id="u-1", workspace_id="ws-1", path="a.bin", backup_ok=True, now=now
    )
    assert tok
    return tok


def _download_verify(tok: str, now: int) -> None:
    download_ticket.verify_download_ticket(tok, now=now)


def _chat(now: int = NOW) -> str:
    ws, uid = str(uuid.uuid4()), str(uuid.uuid4())
    tok, _ = chat_uploads.mint_sandbox_object_token(
        upload_id=uid,
        workspace_id=ws,
        object_key=storage.build_chat_upload_key(ws, uid, "r.pdf"),
        size_bytes=10,
        sha256_hex="a" * 64,
        ttl_s=60,
        now_ts=now,
    )
    return tok


def _chat_verify(tok: str, now: int) -> None:
    chat_uploads.verify_sandbox_object_token(tok, now_ts=now)


def _asr(now: int = NOW) -> str:
    tok, _ = transcriptions.issue_transcription_ticket(
        job_id="asr_1",
        user_id="u-1",
        workspace_id="ws-1",
        thread_id=None,
        source_object_key="k/a.m4a",
        source_size_bytes=10,
        source_sha256="b" * 64,
        ttl_s=60,
        now_ts=now,
    )
    return tok


def _asr_verify(tok: str, now: int) -> None:
    transcriptions.verify_transcription_ticket(tok, now_ts=now)


SITES = {
    "download": (_download, _download_verify, lambda: download_ticket._derive_ticket_hmac_key()),
    "chat": (_chat, _chat_verify, lambda: chat_uploads._get_sandbox_object_hmac_key()),
    "asr": (_asr, _asr_verify, lambda: transcriptions.get_dalton_transcription_ticket_hmac_key()),
}
# Seconds past ``exp`` a site still accepts (download keeps its 5 s clock skew).
GRACE = {"download": download_ticket.DOWNLOAD_TICKET_CLOCK_SKEW_SECONDS, "chat": -1, "asr": -1}
SECRET_ENV = {
    "download": "JWT_SIGNING_SECRET",
    "chat": "INTERNAL_SERVICE_TOKEN",
    "asr": "DALTON_TRANSCRIPTION_TICKET_SECRET",
}


def _rejected(verify, tok: str, now: int) -> None:
    with pytest.raises(HTTPException) as exc:
        verify(tok, now)
    assert exc.value.status_code == 401


@pytest.mark.parametrize("site", SITES)
def test_site_valid_tampered_expired(site: str, secrets_env) -> None:
    mint, verify, _key = SITES[site]
    tok = mint()
    exp = _claims(tok)["exp"]
    verify(tok, exp + GRACE[site])
    _rejected(verify, tok, exp + GRACE[site] + 1)

    body, sig = tok.split(".")
    forged = {**_claims(tok), "exp": exp + 3600}
    forged_body = signed_ticket.b64url_encode(
        json.dumps(forged, separators=(",", ":"), sort_keys=True).encode()
    )
    _rejected(verify, f"{forged_body}.{sig}", NOW)
    _rejected(verify, f"{body}.{'A' * len(sig)}", NOW)


@pytest.mark.parametrize("site", SITES)
@pytest.mark.parametrize("exp", [float("inf"), float("nan"), 1e12])
def test_site_rejects_non_finite_or_float_expiry(site: str, exp: float, secrets_env) -> None:
    mint, verify, key = SITES[site]
    _rejected(verify, _resign(mint(), key(), exp=exp), NOW)


@pytest.mark.parametrize("site", SITES)
def test_site_rejects_wrong_secret(site: str, secrets_env) -> None:
    mint, verify, _key = SITES[site]
    tok = mint()
    secrets_env.setenv(SECRET_ENV[site], "rotated-secret-0123456789abcdef")
    _rejected(verify, tok, NOW)


@pytest.mark.parametrize("src_site", SITES)
@pytest.mark.parametrize("dst_site", SITES)
def test_ticket_from_one_site_rejected_at_another(src_site: str, dst_site: str, secrets_env) -> None:
    if src_site == dst_site:
        return
    mint, _v, _k = SITES[src_site]
    _m, verify, dst_key = SITES[dst_site]
    tok = mint()
    _rejected(verify, tok, NOW)
    # Even signed with the destination's own key, the source purpose is refused.
    _rejected(verify, _resign(tok, dst_key()), NOW)


def test_transcription_ticket_sniff() -> None:
    tok = signed_ticket.sign({"exp": NOW}, key=KEY, purpose=transcriptions.TRANSCRIPTION_TICKET_TYP)
    assert transcriptions.is_transcription_ticket_token(tok)
    assert not transcriptions.is_transcription_ticket_token(
        signed_ticket.sign({"exp": NOW}, key=KEY, purpose=download_ticket.DOWNLOAD_TICKET_TYP)
    )
    assert not transcriptions.is_transcription_ticket_token("a.b.c")


def test_deeply_nested_payload_is_refused_not_raised() -> None:
    body = signed_ticket.b64url_encode(b"[" * 100_000 + b"]" * 100_000)
    sig = signed_ticket.b64url_encode(hmac.new(KEY, body.encode("ascii"), hashlib.sha256).digest())
    token = f"{body}.{sig}"
    assert signed_ticket.peek_purpose(token) is None
    assert signed_ticket.verify(token, key=KEY, purpose="p", now=NOW) is None
    assert not transcriptions.is_transcription_ticket_token(token)


def test_empty_key_or_purpose_fails_closed() -> None:
    token = signed_ticket.sign({"exp": NOW + 60}, key=KEY, purpose="p")
    for key, purpose in ((b"", "p"), (KEY, "")):
        with pytest.raises(ValueError):
            signed_ticket.sign({"exp": NOW + 60}, key=key, purpose=purpose)
        assert signed_ticket.verify(token, key=key, purpose=purpose, now=NOW) is None
