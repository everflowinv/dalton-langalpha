"""Unit tests for unauthenticated ``GET /api/v1/dalton/public-config`` (Batch 4 Steps 4e & 4f)."""

from __future__ import annotations

import base64
import json
import logging
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config import settings as app_settings
from src.dalton import settings as dalton_settings_mod
from src.dalton.app import dalton_router
from src.dalton.deployment_credentials.catalog import BRAND_NAME_KEY, get_field_spec
from src.dalton.settings import get_dalton_config

_SECRET_ENV_VALUES: dict[str, str] = {
    "SUPABASE_SECRET_KEY": "sb_secret_never_leak_999",
    "JWT_SIGNING_SECRET": "jwt_signing_secret_never_leak_0123456789abcdef",
    "INTERNAL_SERVICE_TOKEN": "internal_service_token_never_leak_xyz",
    "BYOK_ENCRYPTION_KEY": "byok_encryption_key_never_leak_abc",
    "OPENAI_API_KEY": "sk-openai-never-leak-123456",
    "FMP_API_KEY": "fmp-secret-never-leak-789",
    "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "google-secret-never-leak",
    "DALTON_FEISHU_APP_SECRET": "feishu-secret-never-leak",
}

_CLEAR_ENV_VARS: tuple[str, ...] = (
    "APP_ENV",
    "DALTON_PROFILE",
    "DALTON_ENABLED",
    "DALTON_AUTH_MODE",
    "BRAND_NAME",
    "DALTON_INVITE_EMAIL_DOMAIN",
    "SUPABASE_URL",
    "SUPABASE_PUBLISHABLE_KEY",
    "AUTH_USER_ID",
    "VITE_COOKIE_DOMAIN",
    "VITE_CONTACT_EMAILS",
    "VITE_PRIVACY_URL",
    *_SECRET_ENV_VALUES.keys(),
)


def _reset_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _CLEAR_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(app_settings, "SUPABASE_URL", "", raising=False)
    monkeypatch.setattr(app_settings, "LOCAL_DEV_USER_ID", "local-dev-user", raising=False)
    monkeypatch.setattr(dalton_settings_mod, "SUPABASE_PUBLISHABLE_KEY", "", raising=False)
    get_dalton_config.cache_clear()


def _make_unauthenticated_client() -> TestClient:
    """Build a TestClient with zero auth overrides to prove the route is unauthenticated."""
    app = FastAPI()
    app.include_router(dalton_router)
    return TestClient(app)


class TestPublicConfigEndpoint:
    def test_local_mode_core_profile_returns_expected_fields_without_auth(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setenv("BRAND_NAME", "Acme Research")
        monkeypatch.setenv("DALTON_INVITE_EMAIL_DOMAIN", "@Acme.Internal")
        monkeypatch.setenv("SUPABASE_URL", "https://unused.supabase.co")
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_unused")
        monkeypatch.setenv("AUTH_USER_ID", "unused-oss-user")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert body == {
            "auth_mode": "local",
            "profile": "core",
            "brand_name": "Acme Research",
            "brand_mark": "langalpha",
            "bot_name": "",
            "invite_email_domain": "acme.internal",
            "default_user_locale": "",
            "onboarding_auto_start": False,
            "curated_empty_means_no_models": False,
            "cookie_domain": "",
            "contact_emails": [],
            "privacy_url": "",
        }
        assert "supabase_url" not in body
        assert "supabase_publishable_key" not in body
        assert "auth_user_id" not in body

    def test_supabase_mode_everflow_profile_matches_everflow_production_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("APP_ENV", "dalton")
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://everflow.supabase.co/")
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_everflow_key")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert body == {
            "auth_mode": "supabase",
            "profile": "everflow",
            "brand_name": "Everflow",
            "brand_mark": "everflow",
            "bot_name": "Dalton",
            "invite_email_domain": "team.dalton.local",
            "default_user_locale": "zh-CN",
            "onboarding_auto_start": True,
            "curated_empty_means_no_models": True,
            "cookie_domain": "",
            "contact_emails": [],
            "privacy_url": "",
            "supabase_url": "https://everflow.supabase.co",
            "supabase_publishable_key": "sb_publishable_everflow_key",
        }
        assert "auth_user_id" not in body

    def test_oss_mode_returns_auth_user_id_and_omits_supabase_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
        monkeypatch.setenv("AUTH_USER_ID", "custom-oss-user")
        monkeypatch.setenv("SUPABASE_URL", "https://ignored.supabase.co")
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_ignored")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert body == {
            "auth_mode": "oss",
            "profile": "core",
            "brand_name": "Dalton",
            "brand_mark": "langalpha",
            "bot_name": "",
            "invite_email_domain": "team.dalton.local",
            "default_user_locale": "",
            "onboarding_auto_start": False,
            "curated_empty_means_no_models": False,
            "cookie_domain": "",
            "contact_emails": [],
            "privacy_url": "",
            "auth_user_id": "custom-oss-user",
        }
        assert "supabase_url" not in body
        assert "supabase_publishable_key" not in body

    def test_oss_mode_defaults_auth_user_id_when_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("APP_ENV", "dalton")
        monkeypatch.setenv("DALTON_AUTH_MODE", "oss")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        body = resp.json()
        assert body["auth_mode"] == "oss"
        assert body["profile"] == "everflow"
        assert body["brand_mark"] == "everflow"
        assert body["auth_user_id"] == "local-dev-user"

    @pytest.mark.parametrize("auth_mode", ["local", "supabase", "oss"])
    def test_never_exposes_secrets_in_any_auth_mode(
        self, monkeypatch: pytest.MonkeyPatch, auth_mode: str
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
        monkeypatch.setenv("SUPABASE_URL", "https://public.supabase.co")
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_only_public")
        for secret_name, secret_val in _SECRET_ENV_VALUES.items():
            monkeypatch.setenv(secret_name, secret_val)

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        serialized = json.dumps(resp.json(), sort_keys=True)
        for secret_name, secret_val in _SECRET_ENV_VALUES.items():
            assert secret_val not in serialized
            assert secret_name.lower() not in serialized.lower()

    def test_delegates_brand_name_to_existing_getter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")

        brand_spy = create_autospec(
            dalton_settings_mod.get_brand_name, return_value="Live Snapshot Brand"
        )
        monkeypatch.setattr(dalton_settings_mod, "get_brand_name", brand_spy)

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        assert resp.json()["brand_name"] == "Live Snapshot Brand"
        brand_spy.assert_called_once_with()

    def test_returns_404_when_dalton_disabled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_ENABLED", "false")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 404

    def test_brand_name_catalog_spec_requires_no_restart(self) -> None:
        spec = get_field_spec(BRAND_NAME_KEY)
        assert spec is not None
        assert spec.requires_restart == "none"

    def test_omits_sb_secret_publishable_key_and_logs_warning_without_value(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _reset_env(monkeypatch)
        secret_key = "sb_secret_accidental_privileged_key_xyz987"
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://everflow.supabase.co")
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", secret_key)

        client = _make_unauthenticated_client()
        with caplog.at_level(logging.WARNING, logger="src.dalton.app.router"):
            resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        body = resp.json()
        assert "supabase_publishable_key" not in body
        assert secret_key not in json.dumps(body)
        # The pair is published all-or-nothing, so the browser keeps its build-time pair.
        assert "supabase_url" not in body
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert secret_key not in warnings[0].getMessage()

    def test_omits_service_role_jwt_publishable_key_and_logs_warning_without_value(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _reset_env(monkeypatch)
        header = (
            base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
            .rstrip(b"=")
            .decode("ascii")
        )
        claims = (
            base64.urlsafe_b64encode(
                json.dumps({"iss": "supabase", "role": "service_role", "exp": 9999999999}).encode()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        service_jwt = f"{header}.{claims}.signature_not_leaked"
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://everflow.supabase.co")
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", service_jwt)

        client = _make_unauthenticated_client()
        with caplog.at_level(logging.WARNING, logger="src.dalton.app.router"):
            resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        body = resp.json()
        assert "supabase_publishable_key" not in body
        assert service_jwt not in json.dumps(body)
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert service_jwt not in warnings[0].getMessage()
        assert "signature_not_leaked" not in warnings[0].getMessage()

    def test_allows_legacy_anon_jwt_publishable_key_without_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _reset_env(monkeypatch)
        header = (
            base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
            .rstrip(b"=")
            .decode("ascii")
        )
        claims = (
            base64.urlsafe_b64encode(json.dumps({"iss": "supabase", "role": "anon"}).encode())
            .rstrip(b"=")
            .decode("ascii")
        )
        anon_jwt = f"{header}.{claims}.anon_sig"
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", "https://everflow.supabase.co")
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", anon_jwt)

        client = _make_unauthenticated_client()
        with caplog.at_level(logging.WARNING, logger="src.dalton.app.router"):
            resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        assert resp.json()["supabase_publishable_key"] == anon_jwt
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []

    @pytest.mark.parametrize(
        ("raw_url", "expected_url"),
        [
            (
                "https://dbuser:supersecret@everflow.supabase.co",
                "https://everflow.supabase.co",
            ),
            (
                "https://dbuser:supersecret@everflow.supabase.co:8443/rest/v1?apikey=leak#frag",
                "https://everflow.supabase.co:8443",
            ),
            (
                "http://admin:pass@[::1]:54321/auth/v1",
                "http://[::1]:54321",
            ),
            (
                "https://everflow.supabase.co/extra/path?foo=bar",
                "https://everflow.supabase.co",
            ),
        ],
    )
    def test_sanitizes_supabase_url_to_origin_without_userinfo_or_path(
        self, monkeypatch: pytest.MonkeyPatch, raw_url: str, expected_url: str
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", raw_url)
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_ok")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        body = resp.json()
        assert body["supabase_url"] == expected_url
        serialized = json.dumps(body)
        assert "dbuser" not in serialized
        assert "supersecret" not in serialized
        assert "admin:pass" not in serialized
        assert "apikey=leak" not in serialized

    @pytest.mark.parametrize(
        "invalid_url",
        [
            "https://[::1",
            "https://[bad]",
            "https://[::1:2:3:4:5:6:7:8:9]",
            "https://bad host.supabase.co",
            "https://bad\thost.supabase.co",
            "https://everflow.supabase.co:99999",
        ],
    )
    def test_invalid_supabase_url_omits_credential_pair_without_breaking_endpoint(
        self, monkeypatch: pytest.MonkeyPatch, invalid_url: str
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("SUPABASE_URL", invalid_url)
        monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "sb_publishable_ok")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "auth_mode": "supabase",
            "profile": "everflow",
            "brand_name": "Everflow",
            "brand_mark": "everflow",
            "bot_name": "Dalton",
            "invite_email_domain": "team.dalton.local",
            "default_user_locale": "zh-CN",
            "onboarding_auto_start": True,
            "curated_empty_means_no_models": True,
            "cookie_domain": "",
            "contact_emails": [],
            "privacy_url": "",
        }
        assert "supabase_url" not in body
        assert "supabase_publishable_key" not in body

    def test_exposes_cookie_domain_contact_emails_and_privacy_url_when_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setenv("VITE_COOKIE_DOMAIN", " .acme.example.com ")
        monkeypatch.setenv("VITE_CONTACT_EMAILS", " support@acme.com , , ops@acme.com ")
        monkeypatch.setenv("VITE_PRIVACY_URL", " https://acme.example.com/legal/privacy?v=2 ")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")

        assert resp.status_code == 200
        body = resp.json()
        assert body["cookie_domain"] == ".acme.example.com"
        assert body["contact_emails"] == ["support@acme.com", "ops@acme.com"]
        assert body["privacy_url"] == "https://acme.example.com/legal/privacy?v=2"

    def test_allows_relative_privacy_url_and_drops_unsafe_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _reset_env(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setenv("VITE_PRIVACY_URL", "/help/everflow/privacy/")

        client = _make_unauthenticated_client()
        resp = client.get("/api/v1/dalton/public-config")
        assert resp.status_code == 200
        assert resp.json()["privacy_url"] == "/help/everflow/privacy/"

        for bad_url in (
            "javascript:alert(1)",
            "//evil.example.com/privacy",
            "https://user:secret@acme.example.com/privacy",
            "ftp://acme.example.com/privacy",
            "https://acme.example.com:99999/privacy",
        ):
            monkeypatch.setenv("VITE_PRIVACY_URL", bad_url)
            resp = client.get("/api/v1/dalton/public-config")
            assert resp.status_code == 200
            assert resp.json()["privacy_url"] == ""
            assert "secret" not in json.dumps(resp.json())

        for bad_domain in (".acme.com; secure", "bad domain.com", ".acme.com\r\nfoo"):
            monkeypatch.setenv("VITE_COOKIE_DOMAIN", bad_domain)
            resp = client.get("/api/v1/dalton/public-config")
            assert resp.status_code == 200
            assert resp.json()["cookie_domain"] == ""
