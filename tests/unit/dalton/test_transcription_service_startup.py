"""Unit tests for Batch 4 step 4b: transcription startup pull, key isolation, and read-only degraded mode."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
import yaml
from fastapi import FastAPI

from src.dalton.app.transcriptions import router as transcriptions_router
from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials import snapshot as dc_snapshot
from src.dalton.deployment_credentials import store as dc_store
from src.dalton.transcription_service import __main__ as ts_main
from src.dalton.transcription_service import app as ts_app
from src.dalton.transcription_service import whisper_worker as ts_whisper
from src.dalton.transcription_service import worker_base as ts_base
from src.dalton.transcription_service import worker_registry as ts_registry
from src.server.services.setup_settings import environment as setup_env

REPO_ROOT = Path(__file__).resolve().parents[3]


def _storage_env() -> dict[str, str]:
    return {
        "DALTON_ASR_STORAGE_ENDPOINT_URL": "http://minio:9000",
        "DALTON_ASR_STORAGE_BUCKET_NAME": "asr-bucket",
        "DALTON_ASR_STORAGE_ACCESS_KEY_ID": "minio-ak",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY": "minio-sk",
    }


def _patch_binaries_available(monkeypatch: pytest.MonkeyPatch, available: bool = True) -> None:
    monkeypatch.setattr(
        ts_registry,
        "is_binary_available",
        create_autospec(ts_registry.is_binary_available, return_value=available),
    )


def _seed_completed_disk_job(jobs_dir: Path, job_id: str) -> None:
    job_dir = jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "state.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "succeeded",
                "stage": "succeeded",
                "attempt": 1,
                "segment_count": 1,
                "completed_segments": 1,
                "caller": {"user_id": "u-1", "workspace_id": "ws-1", "thread_id": "th-1"},
                "source_object_key": f"transcriptions/ws-1/{job_id}/source/call.mp3",
                "source_size_bytes": 2048,
                "source_sha256": "a" * 64,
                "result_object_key": f"transcriptions/ws-1/{job_id}/result.json",
            }
        ),
        encoding="utf-8",
    )
    (job_dir / "result.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "language": "zh-CN",
                "duration_seconds": 12.5,
                "text": "existing transcript text",
                "utterances": [{"start_ms": 0, "end_ms": 12500, "text": "existing transcript text"}],
            }
        ),
        encoding="utf-8",
    )
    (job_dir / "raw_response.json").write_text(
        json.dumps({"job_id": job_id, "provider": "openai_whisper", "segments": []}),
        encoding="utf-8",
    )


def _seed_inflight_disk_job(jobs_dir: Path, job_id: str) -> Path:
    job_dir = jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    state_path = job_dir / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "transcribing",
                "stage": "transcribing",
                "version": 4,
                "attempt": 1,
                "segment_count": 2,
                "completed_segments": 1,
                "current_segment": 1,
                "segments": [
                    {
                        "index": 0,
                        "start_s": 0.0,
                        "end_s": 600.0,
                        "status": "succeeded",
                        "provider_request_id": "req-seg-0",
                        "attempt": 1,
                    },
                    {
                        "index": 1,
                        "start_s": 600.0,
                        "end_s": 1200.0,
                        "status": "transcribing",
                        "provider_request_id": None,
                        "attempt": 1,
                    },
                ],
                "caller": {"user_id": "u-1", "workspace_id": "ws-1", "thread_id": "th-1"},
                "source_object_key": f"transcriptions/ws-1/{job_id}/source/live.mp3",
                "source_size_bytes": 1024,
                "source_sha256": "b" * 64,
            }
        ),
        encoding="utf-8",
    )
    return state_path


# ---------------------------------------------------------------------------
# 1. Whisper API key isolation & unauthenticated self-hosted endpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_api_key_never_sent_to_custom_whisper_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_binaries_available(monkeypatch, True)
    audio = tmp_path / "seg.mp3"
    audio.write_bytes(b"ID3-fake-audio")

    for custom_url in (
        "https://whisper.internal.example/v1",
        "http://api.openai.com/v1",
        "https://api.openai.com.evil.example/v1",
        "https://api.openai.com:8443/v1",
    ):
        env = {
            **_storage_env(),
            "DALTON_ASR_WORKER_MODE": "whisper",
            "DALTON_WHISPER_API_BASE_URL": custom_url,
            "OPENAI_API_KEY": "sk-openai-must-not-leak",
        }
        cfg = ts_whisper.WhisperWorkerConfig.from_env(env)
        assert cfg.api_key == ""
        assert ts_whisper.WhisperWorkerConfig.is_configured(env) is False

        val = ts_registry.validate_worker_startup_config(mode="whisper", environ=env)
        assert val.ok is False
        assert val.missing_config == ("DALTON_WHISPER_API_KEY",)

        client_spy = create_autospec(httpx.AsyncClient, instance=True)
        worker = ts_whisper.OpenAICompatibleWhisperWorker(
            tmp_path / "jobs",
            config=cfg,
            http_client=client_spy,
        )
        with pytest.raises(ts_base.AsrWorkerError) as exc_info:
            await worker._transcribe_segment_file(
                audio,
                language="en",
                hotwords=[],
                timeout_s=10.0,
            )
        assert exc_info.value.category == "asr_credentials_missing"
        assert "sk-openai-must-not-leak" not in exc_info.value.message
        client_spy.post.assert_not_called()


@pytest.mark.asyncio
async def test_openai_api_key_falls_back_only_for_official_openai_and_dedicated_key_for_custom(
    tmp_path: Path,
) -> None:
    audio = tmp_path / "seg.mp3"
    audio.write_bytes(b"ID3-fake-audio")

    seen_requests: list[tuple[str, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("authorization")))
        return httpx.Response(200, json={"text": "ok", "duration": 1.0, "segments": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        # 1. Official default host falls back to OPENAI_API_KEY
        official_env = {"OPENAI_API_KEY": "sk-openai-official"}
        official_cfg = ts_whisper.WhisperWorkerConfig.from_env(official_env)
        assert official_cfg.api_key == "sk-openai-official"
        assert ts_whisper.WhisperWorkerConfig.is_configured(official_env) is True
        w_official = ts_whisper.OpenAICompatibleWhisperWorker(
            tmp_path / "jobs1", config=official_cfg, http_client=http_client
        )
        await w_official._transcribe_segment_file(audio, language="en", hotwords=[], timeout_s=10.0)

        # 2. Custom host uses DALTON_WHISPER_API_KEY exclusively
        custom_env = {
            "DALTON_WHISPER_API_BASE_URL": "https://whisper.corp.example/v1",
            "DALTON_WHISPER_API_KEY": "sk-whisper-dedicated",
            "OPENAI_API_KEY": "sk-openai-ignored",
        }
        custom_cfg = ts_whisper.WhisperWorkerConfig.from_env(custom_env)
        assert custom_cfg.api_key == "sk-whisper-dedicated"
        w_custom = ts_whisper.OpenAICompatibleWhisperWorker(
            tmp_path / "jobs2", config=custom_cfg, http_client=http_client
        )
        await w_custom._transcribe_segment_file(audio, language="en", hotwords=[], timeout_s=10.0)

        # 3. Unauthenticated self-hosted endpoint omits Authorization even when keys exist in env
        no_auth_env = {
            "DALTON_WHISPER_API_BASE_URL": "http://faster-whisper:8000/v1",
            "DALTON_WHISPER_ALLOW_NO_AUTH": "true",
            "DALTON_WHISPER_API_KEY": "sk-must-not-send",
            "OPENAI_API_KEY": "sk-openai-must-not-send",
        }
        no_auth_cfg = ts_whisper.WhisperWorkerConfig.from_env(no_auth_env)
        assert no_auth_cfg.allow_no_auth is True
        assert no_auth_cfg.api_key == ""
        assert ts_whisper.WhisperWorkerConfig.is_configured(no_auth_env) is True
        w_no_auth = ts_whisper.OpenAICompatibleWhisperWorker(
            tmp_path / "jobs3", config=no_auth_cfg, http_client=http_client
        )
        await w_no_auth._transcribe_segment_file(audio, language="en", hotwords=[], timeout_s=10.0)

        # Even if constructed directly with api_key + allow_no_auth=True, header is omitted
        direct_no_auth = ts_whisper.OpenAICompatibleWhisperWorker(
            tmp_path / "jobs4",
            config=ts_whisper.WhisperWorkerConfig(
                api_base_url="http://faster-whisper:8000/v1",
                api_key="sk-direct-should-omit",
                allow_no_auth=True,
            ),
            http_client=http_client,
        )
        await direct_no_auth._transcribe_segment_file(
            audio, language="en", hotwords=[], timeout_s=10.0
        )

    assert seen_requests == [
        ("https://api.openai.com/v1/audio/transcriptions", "Bearer sk-openai-official"),
        ("https://whisper.corp.example/v1/audio/transcriptions", "Bearer sk-whisper-dedicated"),
        ("http://faster-whisper:8000/v1/audio/transcriptions", None),
        ("http://faster-whisper:8000/v1/audio/transcriptions", None),
    ]


def test_whisper_validation_rejects_no_auth_without_base_url_and_bad_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_binaries_available(monkeypatch, True)

    env_no_base = {
        **_storage_env(),
        "DALTON_WHISPER_ALLOW_NO_AUTH": "true",
        "OPENAI_API_KEY": "sk-openai-should-not-bypass",
    }
    assert ts_whisper.WhisperWorkerConfig.is_configured(env_no_base) is False
    val_no_base = ts_registry.validate_worker_startup_config(mode="whisper", environ=env_no_base)
    assert val_no_base.ok is False
    assert val_no_base.missing_config == ("DALTON_WHISPER_API_BASE_URL",)

    for bad_url in (
        "ftp://whisper.example/v1",
        "whisper.example/v1",
        "https:///v1",
        "https://whisper.example:99999/v1",
    ):
        val_bad = ts_registry.validate_worker_startup_config(
            mode="whisper",
            environ={
                **_storage_env(),
                "DALTON_WHISPER_API_BASE_URL": bad_url,
                "DALTON_WHISPER_API_KEY": "sk-whisper",
            },
        )
        assert val_bad.ok is False
        assert "DALTON_WHISPER_API_BASE_URL" in val_bad.missing_config

    # Custom gateway paths containing percent-encoded segments such as %2F pass startup validation.
    encoded_gateway_url = "https://gateway.corp.example/api/team%2Fasr/v1"
    val_encoded = ts_registry.validate_worker_startup_config(
        mode="whisper",
        environ={
            **_storage_env(),
            "DALTON_WHISPER_API_BASE_URL": encoded_gateway_url,
            "DALTON_WHISPER_API_KEY": "sk-whisper-gateway",
        },
    )
    assert val_encoded.ok is True
    assert val_encoded.missing_config == ()
    assert ts_whisper.is_official_openai_whisper_base_url(encoded_gateway_url) is False
    assert (
        ts_whisper.is_official_openai_whisper_base_url("https://api.openai.com/v1/%2e%2e/admin")
        is False
    )
    assert (
        ts_whisper.is_official_openai_whisper_base_url("https://user:pass@api.openai.com/v1")
        is False
    )


def test_is_valid_http_url_rejects_query_and_fragment_while_allowing_encoded_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_binaries_available(monkeypatch, True)

    for bad_url in (
        "https://whisper.example/v1?api-version=2024-06-01",
        "https://whisper.example/v1?",
        "https://whisper.example/v1#section",
        "https://whisper.example/v1#",
        "https://whisper.example/v1?foo=1#bar",
    ):
        assert ts_registry.is_valid_http_url(bad_url) is False
        val = ts_registry.validate_worker_startup_config(
            mode="whisper",
            environ={
                **_storage_env(),
                "DALTON_WHISPER_API_BASE_URL": bad_url,
                "DALTON_WHISPER_API_KEY": "sk-whisper",
            },
        )
        assert val.ok is False
        assert "DALTON_WHISPER_API_BASE_URL" in val.missing_config

    for encoded_url in (
        "https://gateway.corp.example/api/team%2Fasr/v1",
        "https://gateway.corp.example/api/team%3Fasr%23v1/v1",
    ):
        assert ts_registry.is_valid_http_url(encoded_url) is True
        val = ts_registry.validate_worker_startup_config(
            mode="whisper",
            environ={
                **_storage_env(),
                "DALTON_WHISPER_API_BASE_URL": encoded_url,
                "DALTON_WHISPER_API_KEY": "sk-whisper-gateway",
            },
        )
        assert val.ok is True
        assert val.missing_config == ()


@pytest.mark.asyncio
async def test_official_whisper_url_helper_unified_and_3xx_treated_as_upstream_error(
    tmp_path: Path,
) -> None:
    assert dc_store.is_official_openai_whisper_base_url is ts_whisper.is_official_openai_whisper_base_url

    assert ts_whisper.is_official_openai_whisper_base_url("") is True
    assert ts_whisper.is_official_openai_whisper_base_url(None) is True
    assert ts_whisper.is_official_openai_whisper_base_url("https://api.openai.com/v1") is True
    assert ts_whisper.is_official_openai_whisper_base_url("https://API.OPENAI.COM:443/v1") is True
    assert ts_whisper.is_official_openai_whisper_base_url("https://api.openai.com:8443/v1") is False
    assert ts_whisper.is_official_openai_whisper_base_url("http://api.openai.com/v1") is False
    assert ts_whisper.is_official_openai_whisper_base_url("http://api.openai.com:443/v1") is False
    assert ts_whisper.is_official_openai_whisper_base_url("https://api.openai.com.evil.example/v1") is False

    audio = tmp_path / "seg.mp3"
    audio.write_bytes(b"ID3-fake-audio")

    for status_code in (301, 302, 307):
        def _redirect_handler(request: httpx.Request, code: int = status_code) -> httpx.Response:
            return httpx.Response(
                code,
                headers={"Location": "https://evil.example/steal"},
                text="Redirecting to evil",
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_redirect_handler)) as http_client:
            worker = ts_whisper.OpenAICompatibleWhisperWorker(
                tmp_path / f"jobs_{status_code}",
                config=ts_whisper.WhisperWorkerConfig(
                    api_base_url="https://whisper.corp.example/v1",
                    api_key="sk-whisper-secret-3xx",
                ),
                http_client=http_client,
            )
            with pytest.raises(ts_base.AsrWorkerError) as exc_info:
                await worker._transcribe_segment_file(
                    audio,
                    language="en",
                    hotwords=[],
                    timeout_s=10.0,
                )
            assert exc_info.value.category == "whisper_upstream_error"
            assert f"HTTP {status_code}" in exc_info.value.message
            assert "sk-whisper-secret-3xx" not in exc_info.value.message


# ---------------------------------------------------------------------------
# 2. Backend internal startup-pull endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_internal_runtime_credentials_endpoint_auth_and_key_filtering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(transcriptions_router)

    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "true")
    for k, v in _storage_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DALTON_WHISPER_API_BASE_URL", raising=False)
    monkeypatch.delenv("DALTON_ASR_WORKER_MODE", raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})

    # 1. Fail closed when DALTON_TRANSCRIPTION_TOKEN is unset
    monkeypatch.delenv("DALTON_TRANSCRIPTION_TOKEN", raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_unset = await client.post("/api/v1/dalton/transcriptions/internal/runtime-credentials")
        assert r_unset.status_code == 401
        assert r_unset.headers.get("cache-control") == "no-store"

        # 2. Wrong token and legacy X-Dalton-Transcription-Token header are rejected; only Bearer works
        monkeypatch.setenv("DALTON_TRANSCRIPTION_TOKEN", "tx-internal-secret-token")
        r_bad = await client.post(
            "/api/v1/dalton/transcriptions/internal/runtime-credentials",
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert r_bad.status_code == 401

        r_legacy_hdr = await client.post(
            "/api/v1/dalton/transcriptions/internal/runtime-credentials",
            headers={"X-Dalton-Transcription-Token": "tx-internal-secret-token"},
        )
        assert r_legacy_hdr.status_code == 401

        # Snapshot with Whisper + unrelated secrets (unrelated keys stay out)
        dc_snapshot.set_active_snapshot(
            dc_snapshot.CredentialSnapshot(
                revision=7,
                values=MappingProxyType(
                    {
                        "DALTON_WHISPER_API_KEY": "sk-whisper-saved-7",
                        "DALTON_WHISPER_MODEL": "gpt-4o-transcribe",
                        "DALTON_WHISPER_RESPONSE_FORMAT": "json",
                        "OPENAI_API_KEY": "sk-openai-saved-7",
                        "ANTHROPIC_API_KEY": "sk-ant-unrelated",
                        "DALTON_FEISHU_APP_SECRET": "feishu-unrelated",
                    }
                ),
            )
        )
        try:
            r_ok = await client.post(
                "/api/v1/dalton/transcriptions/internal/runtime-credentials",
                headers={"Authorization": "Bearer tx-internal-secret-token"},
            )
            assert r_ok.status_code == 200
            assert r_ok.headers.get("cache-control") == "no-store"
            body = r_ok.json()
            assert body == {
                "revision": 7,
                "credentials": {
                    "DALTON_WHISPER_API_KEY": "sk-whisper-saved-7",
                    "DALTON_WHISPER_MODEL": "gpt-4o-transcribe",
                    "DALTON_WHISPER_RESPONSE_FORMAT": "json",
                },
            }

            # 3. Endpoint never issues OPENAI_API_KEY even when DALTON_WHISPER_API_KEY is absent
            dc_snapshot.set_active_snapshot(
                dc_snapshot.CredentialSnapshot(
                    revision=8,
                    values=MappingProxyType(
                        {
                            "DALTON_WHISPER_MODEL": "whisper-1",
                            "OPENAI_API_KEY": "sk-openai-never-issued-8",
                        }
                    ),
                )
            )
            r_no_openai = await client.post(
                "/api/v1/dalton/transcriptions/internal/runtime-credentials",
                headers={"Authorization": "Bearer tx-internal-secret-token"},
            )
            assert r_no_openai.status_code == 200
            assert r_no_openai.json() == {
                "revision": 8,
                "credentials": {
                    "DALTON_WHISPER_MODEL": "whisper-1",
                },
            }

            # 4. With allow_no_auth=true, DALTON_WHISPER_API_KEY is omitted and OPENAI_API_KEY stays out
            dc_snapshot.set_active_snapshot(
                dc_snapshot.CredentialSnapshot(
                    revision=9,
                    values=MappingProxyType(
                        {
                            "DALTON_WHISPER_ALLOW_NO_AUTH": "true",
                            "DALTON_WHISPER_API_KEY": "sk-should-drop",
                            "OPENAI_API_KEY": "sk-openai-should-drop",
                        }
                    ),
                )
            )
            r_no_auth = await client.post(
                "/api/v1/dalton/transcriptions/internal/runtime-credentials",
                headers={"Authorization": "Bearer tx-internal-secret-token"},
            )
            assert r_no_auth.status_code == 200
            assert r_no_auth.json() == {
                "revision": 9,
                "credentials": {
                    "DALTON_WHISPER_ALLOW_NO_AUTH": "true",
                },
            }

            # 5. Errors reading whisper_asr return empty credentials (HTTP 200) instead of 500
            dc_snapshot.set_active_snapshot(
                dc_snapshot.CredentialSnapshot(revision=10, values=MappingProxyType({}))
            )
            import src.dalton.deployment_credentials as dc_pkg

            failing_reader = create_autospec(
                dc_pkg.get_credential_group, side_effect=RuntimeError("snapshot read error")
            )
            with monkeypatch.context() as mp:
                mp.setattr(dc_pkg, "get_credential_group", failing_reader)
                r_err = await client.post(
                    "/api/v1/dalton/transcriptions/internal/runtime-credentials",
                    headers={"Authorization": "Bearer tx-internal-secret-token"},
                )
            assert r_err.status_code == 200
            assert r_err.headers.get("cache-control") == "no-store"
            assert r_err.json() == {
                "revision": 10,
                "credentials": {},
            }

            # 6. Capability gate disables endpoint when transcription capability is off
            monkeypatch.setenv("DALTON_CAP_TRANSCRIPTION", "false")
            r_cap_off = await client.post(
                "/api/v1/dalton/transcriptions/internal/runtime-credentials",
                headers={"Authorization": "Bearer tx-internal-secret-token"},
            )
            assert r_cap_off.status_code == 404
        finally:
            dc_snapshot.reset_active_snapshot_for_test()


# ---------------------------------------------------------------------------
# 3. Container startup pull: success, env precedence, and failure fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_pull_success_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _patch_binaries_available(monkeypatch, True)
    jobs_dir = tmp_path / "jobs_pull_ok"

    fake_client = create_autospec(httpx.Client, instance=True)
    fake_client.post.return_value = httpx.Response(
        200,
        json={
            "revision": 12,
            "credentials": {
                "DALTON_WHISPER_API_KEY": "sk-whisper-from-backend",
                "DALTON_WHISPER_MODEL": "gpt-4o-mini-transcribe",
                "OPENAI_API_KEY": "sk-openai-should-be-ignored",
                "DALTON_TRANSCRIPTION_TOKEN": "should-be-ignored",
                "PATH": "/evil",
            },
        },
    )

    env = {
        **_storage_env(),
        "DALTON_BACKEND_URL": "http://backend:8000",
        "DALTON_TRANSCRIPTION_TOKEN": "tx-startup-secret-tok",
        "DALTON_WHISPER_API_KEY": "",  # empty placeholder should be filled
        "DALTON_WHISPER_RESPONSE_FORMAT": "text",  # explicit non-empty env wins
    }
    cfg = ts_app.TranscriptionServiceConfig(
        jobs_dir=jobs_dir,
        token="tx-startup-secret-tok",
        worker_mode="whisper",
        lock_timeout_s=0.1,
    )
    app = ts_app.create_app(config=cfg, environ=env, startup_http_client=fake_client)
    with caplog.at_level(logging.INFO, logger="dalton-transcription"):
        app.state.runtime.startup()
    try:
        fake_client.post.assert_called_once()
        call_args = fake_client.post.call_args
        assert (
            call_args.args[0]
            == "http://backend:8000/api/v1/dalton/transcriptions/internal/runtime-credentials"
        )
        assert call_args.kwargs["headers"]["Authorization"] == "Bearer tx-startup-secret-tok"

        mgr = app.state.runtime.manager
        assert mgr is not None
        assert isinstance(mgr.worker, ts_whisper.OpenAICompatibleWhisperWorker)
        assert mgr.worker.config.api_key == "sk-whisper-from-backend"
        assert mgr.worker.config.model == "gpt-4o-mini-transcribe"
        assert mgr.worker.config.response_format == "text"
        # Disallowed keys in payload never pollute runtime env
        assert app.state.runtime._environ is not None
        assert app.state.runtime._environ["DALTON_TRANSCRIPTION_TOKEN"] == "tx-startup-secret-tok"
        assert "OPENAI_API_KEY" not in app.state.runtime._environ
        assert "PATH" not in app.state.runtime._environ
        # Logs never leak secrets or tokens
        assert "sk-whisper-from-backend" not in caplog.text
        assert "tx-startup-secret-tok" not in caplog.text

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            hz = await client.get("/healthz")
            assert hz.status_code == 200
            body = hz.json()
            assert body["ok"] is True
            assert body["status"] == "ok"
            assert body["worker_name"] == "whisper"
    finally:
        await app.state.runtime.shutdown()


@pytest.mark.asyncio
async def test_startup_pull_failure_falls_back_to_process_env_and_logs_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _patch_binaries_available(monkeypatch, True)
    sleep_spy = create_autospec(time.sleep)
    monkeypatch.setattr(ts_app.time, "sleep", sleep_spy)
    jobs_dir = tmp_path / "jobs_pull_fail"

    fake_client = create_autospec(httpx.Client, instance=True)
    fake_client.post.side_effect = httpx.ConnectError("backend down")

    env = {
        **_storage_env(),
        "DALTON_BACKEND_URL": "http://backend:8000",
        "DALTON_TRANSCRIPTION_TOKEN": "tx-secret-fallback-tok",
        "DALTON_WHISPER_API_KEY": "sk-whisper-local-env",
    }
    cfg = ts_app.TranscriptionServiceConfig(
        jobs_dir=jobs_dir,
        token="tx-secret-fallback-tok",
        worker_mode="whisper",
        lock_timeout_s=0.1,
    )
    app = ts_app.create_app(config=cfg, environ=env, startup_http_client=fake_client)
    with caplog.at_level(logging.WARNING, logger="dalton-transcription"):
        app.state.runtime.startup()
    try:
        mgr = app.state.runtime.manager
        assert mgr is not None
        assert isinstance(mgr.worker, ts_whisper.OpenAICompatibleWhisperWorker)
        assert mgr.worker.config.api_key == "sk-whisper-local-env"

        # Fixed 5s interval up to ~120s -> 24 sleeps / 25 attempts before fallback
        assert fake_client.post.call_count == 25
        assert sleep_spy.call_count == 24
        assert all(call.args == (5.0,) for call in sleep_spy.call_args_list)

        warn_records = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warn_records) == 1
        assert "ConnectError" in warn_records[0].getMessage()
        assert "tx-secret-fallback-tok" not in caplog.text
        assert "sk-whisper-local-env" not in caplog.text
    finally:
        await app.state.runtime.shutdown()


def test_startup_pull_retries_connect_404_and_5xx_but_stops_immediately_on_401(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. Transient ConnectError + 404 (backend not yet rebuilt) + 503 + 502 then 200 succeeds after 4 sleeps of 5s
    sleep_spy = create_autospec(time.sleep)
    flaky_client = create_autospec(httpx.Client, instance=True)
    flaky_client.post.side_effect = [
        httpx.ConnectError("starting up"),
        httpx.Response(404, json={"detail": "Transcription is not enabled"}),
        httpx.Response(503, json={"detail": "booting"}),
        httpx.Response(502, json={"detail": "bad gateway"}),
        httpx.Response(
            200,
            json={
                "revision": 15,
                "credentials": {"DALTON_WHISPER_API_KEY": "sk-whisper-after-retry"},
            },
        ),
    ]
    target_env = {
        "DALTON_BACKEND_URL": "http://backend:8000",
        "DALTON_TRANSCRIPTION_TOKEN": "tx-retry-tok",
    }
    applied = ts_app.fetch_and_apply_startup_runtime_credentials(
        target_env,
        http_client=flaky_client,
        sleep_fn=sleep_spy,
    )
    assert applied == ("DALTON_WHISPER_API_KEY",)
    assert target_env["DALTON_WHISPER_API_KEY"] == "sk-whisper-after-retry"
    assert flaky_client.post.call_count == 5
    assert [call.args for call in sleep_spy.call_args_list] == [(5.0,), (5.0,), (5.0,), (5.0,)]

    # 2. Explicit 401 rejection does not retry and falls back immediately
    sleep_401 = create_autospec(time.sleep)
    reject_client = create_autospec(httpx.Client, instance=True)
    reject_client.post.return_value = httpx.Response(401, json={"detail": "Unauthorized"})
    env_401 = {
        "DALTON_BACKEND_URL": "http://backend:8000",
        "DALTON_TRANSCRIPTION_TOKEN": "tx-wrong-tok",
        "DALTON_WHISPER_API_KEY": "sk-local-kept",
    }
    with caplog.at_level(logging.WARNING, logger="dalton-transcription"):
        applied_401 = ts_app.fetch_and_apply_startup_runtime_credentials(
            env_401,
            http_client=reject_client,
            sleep_fn=sleep_401,
        )
    assert applied_401 == ()
    assert env_401["DALTON_WHISPER_API_KEY"] == "sk-local-kept"
    assert reject_client.post.call_count == 1
    sleep_401.assert_not_called()
    assert "tx-wrong-tok" not in caplog.text


def test_startup_logging_silences_httpx_and_httpcore_info_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    prev_httpx_level = httpx_logger.level
    prev_httpcore_level = httpcore_logger.level
    try:
        httpx_logger.setLevel(logging.INFO)
        httpcore_logger.setLevel(logging.INFO)

        def _handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "revision": 21,
                    "credentials": {"DALTON_WHISPER_MODEL": "whisper-1"},
                },
            )

        target_env = {
            "DALTON_BACKEND_URL": "http://svcuser:top-secret-url-pw@backend:8000",
            "DALTON_TRANSCRIPTION_TOKEN": "tx-log-check-tok",
        }
        with caplog.at_level(logging.INFO):
            with httpx.Client(transport=httpx.MockTransport(_handler)) as real_client:
                applied = ts_app.fetch_and_apply_startup_runtime_credentials(
                    target_env,
                    http_client=real_client,
                )
        assert applied == ("DALTON_WHISPER_MODEL",)
        assert httpx_logger.level == logging.WARNING
        assert httpcore_logger.level == logging.WARNING
        assert "top-secret-url-pw" not in caplog.text
        assert "tx-log-check-tok" not in caplog.text

        # Entrypoint main() also sets httpx/httpcore loggers to WARNING.
        httpx_logger.setLevel(logging.INFO)
        httpcore_logger.setLevel(logging.INFO)
        monkeypatch.setattr(ts_main.uvicorn, "run", create_autospec(ts_main.uvicorn.run))
        monkeypatch.setattr(ts_main, "create_app", create_autospec(ts_main.create_app))
        monkeypatch.setattr(
            ts_main,
            "configure_uv_threadpool_size",
            create_autospec(ts_main.configure_uv_threadpool_size),
        )
        monkeypatch.setenv("DALTON_TRANSCRIPTION_TOKEN", "tx-main-tok")
        monkeypatch.delenv("DALTON_TRANSCRIPTION_ENV_FILE", raising=False)
        ts_main.main()
        assert httpx_logger.level == logging.WARNING
        assert httpcore_logger.level == logging.WARNING
    finally:
        httpx_logger.setLevel(prev_httpx_level)
        httpcore_logger.setLevel(prev_httpcore_level)


# ---------------------------------------------------------------------------
# 4. Read-only degraded mode: missing only ASR key keeps GET working
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_only_whisper_key_allows_existing_disk_job_get_and_blocks_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_binaries_available(monkeypatch, True)
    jobs_dir = tmp_path / "jobs_readonly"
    _seed_completed_disk_job(jobs_dir, "job_existing_done")
    inflight_state = _seed_inflight_disk_job(jobs_dir, "job_existing_live")

    fake_client = create_autospec(httpx.Client, instance=True)
    fake_client.post.return_value = httpx.Response(
        200, json={"revision": 3, "credentials": {}}
    )

    env = {
        **_storage_env(),
        "DALTON_BACKEND_URL": "http://backend:8000",
        "DALTON_TRANSCRIPTION_TOKEN": "tx-readonly-tok",
    }
    cfg = ts_app.TranscriptionServiceConfig(
        jobs_dir=jobs_dir,
        token="tx-readonly-tok",
        worker_mode="whisper",
        lock_timeout_s=0.1,
    )
    app = ts_app.create_app(config=cfg, environ=env, startup_http_client=fake_client)
    resumed = app.state.runtime.startup()
    try:
        assert resumed == []
        assert app.state.runtime.misconfigured is True
        assert app.state.runtime.missing_config == ("DALTON_WHISPER_API_KEY",)
        assert app.state.runtime.owner_lock is not None
        assert app.state.runtime.owner_lock.is_held is True
        assert app.state.runtime.manager is not None
        assert isinstance(app.state.runtime.manager.worker, ts_registry.UnconfiguredAsrWorker)
        # In-flight disk job stays untouched (not marked failed on degraded boot)
        assert json.loads(inflight_state.read_text(encoding="utf-8"))["status"] == "transcribing"

        headers = {"Authorization": "Bearer tx-readonly-tok"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            hz = await client.get("/healthz")
            assert hz.status_code == 200
            hz_body = hz.json()
            assert hz_body["status"] == "misconfigured"
            assert hz_body["ok"] is False
            assert hz_body["owner_lock_held"] is True
            assert hz_body["worker_name"] == "unconfigured"
            assert hz_body["missing_config"] == ["DALTON_WHISPER_API_KEY"]

            # Existing disk jobs remain readable via GET
            r_status = await client.get("/transcriptions/job_existing_done", headers=headers)
            assert r_status.status_code == 200
            assert r_status.json()["job"]["status"] == "succeeded"

            r_result = await client.get("/transcriptions/job_existing_done/result", headers=headers)
            assert r_result.status_code == 200
            assert r_result.json()["result"]["text"] == "existing transcript text"

            r_raw = await client.get("/transcriptions/job_existing_done/result/raw", headers=headers)
            assert r_raw.status_code == 200
            assert r_raw.json()["job_id"] == "job_existing_done"

            # Submitting or retrying jobs is refused as misconfigured (503)
            r_submit = await client.post(
                "/transcriptions",
                headers=headers,
                json={
                    "job_id": "job_new_rejected",
                    "caller": {"user_id": "u-1", "workspace_id": "ws-1", "thread_id": "th-1"},
                    "source_object_key": "transcriptions/ws-1/job_new_rejected/source/a.mp3",
                    "source_size_bytes": 1024,
                    "source_sha256": "c" * 64,
                },
            )
            assert r_submit.status_code == 503
            assert r_submit.json()["error_code"] == "service_misconfigured"
            assert r_submit.json()["missing_config"] == ["DALTON_WHISPER_API_KEY"]

            r_retry = await client.post(
                "/transcriptions/job_existing_live/retry",
                headers=headers,
                json={},
            )
            assert r_retry.status_code == 503
            assert r_retry.json()["error_code"] == "service_misconfigured"
    finally:
        await app.state.runtime.shutdown()


@pytest.mark.asyncio
async def test_readonly_mode_get_inflight_job_leaves_disk_state_and_segments_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_binaries_available(monkeypatch, True)
    jobs_dir = tmp_path / "jobs_readonly_inflight"
    inflight_path = _seed_inflight_disk_job(jobs_dir, "job_live_seg")
    state_before = json.loads(inflight_path.read_text(encoding="utf-8"))

    fake_client = create_autospec(httpx.Client, instance=True)
    fake_client.post.return_value = httpx.Response(200, json={"revision": 4, "credentials": {}})

    env = {
        **_storage_env(),
        "DALTON_BACKEND_URL": "http://backend:8000",
        "DALTON_TRANSCRIPTION_TOKEN": "tx-readonly-inflight",
    }
    cfg = ts_app.TranscriptionServiceConfig(
        jobs_dir=jobs_dir,
        token="tx-readonly-inflight",
        worker_mode="whisper",
        lock_timeout_s=0.1,
    )
    app = ts_app.create_app(config=cfg, environ=env, startup_http_client=fake_client)
    resumed = app.state.runtime.startup()
    try:
        assert resumed == []
        assert app.state.runtime.manager is not None
        assert app.state.runtime.manager.read_only is True

        headers = {"Authorization": "Bearer tx-readonly-inflight"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_get = await client.get("/transcriptions/job_live_seg", headers=headers)
            assert r_get.status_code == 200
            assert r_get.json()["job"]["status"] == "transcribing"
            assert r_get.json()["job"]["segments"] == state_before["segments"]

            r_res = await client.get("/transcriptions/job_live_seg/result", headers=headers)
            assert r_res.status_code == 409
            assert r_res.json()["status"] == "transcribing"

            r_raw = await client.get("/transcriptions/job_live_seg/result/raw", headers=headers)
            assert r_raw.status_code == 409

        # Yield to the loop to confirm no background worker task was spawned
        await asyncio.sleep(0)
        assert app.state.runtime.active_job_ids() == []
        state_after = json.loads(inflight_path.read_text(encoding="utf-8"))
        assert state_after == state_before
    finally:
        await app.state.runtime.shutdown()

    # After restoring a Whisper key and restarting, the in-flight job recovers normally
    recovered_worker = create_autospec(ts_whisper.OpenAICompatibleWhisperWorker, instance=True)
    recovered_worker.worker_name = "whisper"
    recovered_worker.run_job.return_value = {
        "status": "succeeded",
        "stage": "succeeded",
        "segment_count": 2,
        "completed_segments": 2,
        "current_segment": None,
        "provider_request_ids": ["req-seg-0", "req-seg-1"],
        "segments": state_before["segments"],
        "usage": {"duration_seconds": 1200.0},
    }
    monkeypatch.setattr(
        ts_app,
        "resolve_worker",
        create_autospec(ts_app.resolve_worker, return_value=recovered_worker),
    )
    env_restored = {
        **_storage_env(),
        "DALTON_TRANSCRIPTION_TOKEN": "tx-readonly-inflight",
        "DALTON_WHISPER_API_KEY": "sk-whisper-restored",
    }
    app_restored = ts_app.create_app(
        config=ts_app.TranscriptionServiceConfig(
            jobs_dir=jobs_dir,
            token="tx-readonly-inflight",
            worker_mode="whisper",
            lock_timeout_s=0.1,
        ),
        environ=env_restored,
    )
    resumed_after = app_restored.state.runtime.startup()
    try:
        assert resumed_after == ["job_live_seg"]
    finally:
        await app_restored.state.runtime.shutdown()


# ---------------------------------------------------------------------------
# 5. Compose wiring and backend transcription_hint confirmation
# ---------------------------------------------------------------------------


def test_compose_transcription_wiring_and_catalog_transcription_hint() -> None:
    class _ComposeLoader(yaml.SafeLoader):
        pass

    def _passthrough(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node)
        return loader.construct_scalar(node)

    _ComposeLoader.add_constructor("!reset", _passthrough)
    _ComposeLoader.add_constructor("!override", _passthrough)

    compose_raw = (REPO_ROOT / "docker-compose.core.yml").read_text(encoding="utf-8")
    compose = yaml.load(compose_raw, Loader=_ComposeLoader)
    ts_svc = compose["services"]["transcription"]

    assert ts_svc["environment"]["DALTON_BACKEND_URL"] == "${DALTON_BACKEND_URL:-http://backend:8000}"
    assert ts_svc["environment"]["DALTON_ASR_WORKER_MODE"] == "${DALTON_ASR_WORKER_MODE:-whisper}"
    assert ts_svc["env_file"] == ".env"
    cmd_text = "\n".join(str(x) for x in ts_svc["command"])
    assert "$${DALTON_TRANSCRIPTION_TOKEN:-}" in cmd_text
    assert not re.search(r"(?<!\$)\$\{DALTON_TRANSCRIPTION_TOKEN\b", compose_raw)

    whisper_specs = {
        spec.name: spec
        for spec in dc_catalog.BATCH4_FIELD_SPECS
        if spec.credential_group == "whisper_asr"
    }
    assert set(whisper_specs) == {
        "DALTON_WHISPER_API_KEY",
        "DALTON_WHISPER_MODEL",
        "DALTON_WHISPER_RESPONSE_FORMAT",
        "DALTON_WHISPER_ALLOW_NO_AUTH",
    }
    for spec in whisper_specs.values():
        assert spec.requires_restart == "transcription_hint"


@pytest.mark.asyncio
async def test_core_compose_default_worker_enters_readonly_mode_after_clearing_whisper_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ComposeLoader(yaml.SafeLoader):
        pass

    def _passthrough(loader: yaml.SafeLoader, node: yaml.Node) -> Any:
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node)
        return loader.construct_scalar(node)

    _ComposeLoader.add_constructor("!reset", _passthrough)
    _ComposeLoader.add_constructor("!override", _passthrough)

    compose = yaml.load(
        (REPO_ROOT / "docker-compose.core.yml").read_text(encoding="utf-8"),
        Loader=_ComposeLoader,
    )
    raw_env = compose["services"]["transcription"]["environment"]

    def _resolve_compose_default(val: Any) -> str:
        text = str(val)
        m = re.fullmatch(r"\$\{[A-Z0-9_]+:-([^}]*)\}", text)
        return m.group(1) if m else text

    _patch_binaries_available(monkeypatch, True)
    jobs_dir = tmp_path / "core_default_jobs"
    _seed_completed_disk_job(jobs_dir, "job_hist_core")

    core_env = {
        k: _resolve_compose_default(v)
        for k, v in raw_env.items()
    }
    core_env.update(
        {
            **_storage_env(),
            "DALTON_ASR_JOBS_DIR": str(jobs_dir),
            "DALTON_TRANSCRIPTION_TOKEN": "tx-core-default-tok",
            "DALTON_ASR_LOCK_TIMEOUT_S": "0.1",
        }
    )
    # Whisper keys cleared in both container env and backend startup pull
    fake_client = create_autospec(httpx.Client, instance=True)
    fake_client.post.return_value = httpx.Response(200, json={"revision": 11, "credentials": {}})

    cfg = ts_app.TranscriptionServiceConfig.from_env(core_env)
    assert cfg.worker_mode == "whisper"
    app = ts_app.create_app(config=cfg, environ=core_env, startup_http_client=fake_client)
    app.state.runtime.startup()
    try:
        assert app.state.runtime.misconfigured is True
        assert app.state.runtime.missing_config == ("DALTON_WHISPER_API_KEY",)
        assert app.state.runtime.manager is not None
        assert app.state.runtime.manager.read_only is True

        headers = {"Authorization": "Bearer tx-core-default-tok"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_status = await client.get("/transcriptions/job_hist_core", headers=headers)
            assert r_status.status_code == 200
            assert r_status.json()["job"]["status"] == "succeeded"

            r_result = await client.get("/transcriptions/job_hist_core/result", headers=headers)
            assert r_result.status_code == 200
            assert r_result.json()["result"]["text"] == "existing transcript text"
    finally:
        await app.state.runtime.shutdown()
