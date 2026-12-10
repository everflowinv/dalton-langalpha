"""Unit tests for research-host `/internal/market-digest/*` and `/internal/ai-finance/*` routes (lane 278 Step 1).

Covers:
  1. Official startup (`build_config_from_env`) writing automation keys from `--env-file` (`research-host.env`)
     into `os.environ` (overwriting empty shared `.env` and stale inherited values, leaving absent keys untouched,
     normalizing relative `DALTON_RESEARCH_HOME` / `DALTON_RESEARCH_CODE` to absolute paths, ignoring disallowed keys
     `DALTON_MARKET_DIGEST_RUN_SH` / `HTTP_PROXY` / `HTTPS_PROXY`, and enforcing `--env-file` over `DALTON_RESEARCH_HOST_ENV_FILE`).
  2. Distinct inbound (`DALTON_RESEARCH_ADMIN_TOKEN`) vs outbound Feishu mail callback (`DALTON_BRIDGE_ADMIN_TOKEN`).
  3. Admin token isolation across all 11 routes (sandbox MCP token / missing token -> 401).
  4. Capability gating (disabled at startup or dynamically -> 403 `capability_disabled`).
  5. Drain gating (`POST /admin/drain` -> 503 `service_draining`).
  6. `ai-finance/prepare` & `prepare-probe` sharing the canonical connector dispatcher:
     - live `ALPHAENGINE` capability check;
     - external caller visibility enforcement;
     - re-signing automation caller identity when per-request signature is missing/invalid.
  7. Streaming request body cap (1 MiB / 256 KiB early 413 cutoff, incl. chunked stream) and read timeout (15s default).
  8. HTTP JSON parse error parity (`400 {"ok": False, "error": "Parse error"}`, `prepare-probe` blank body allowed).
  9. Direct response parity against `researchdata_bridge.py` on identical Market Digest & AI Finance inputs.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from unittest.mock import create_autospec

from fastapi.testclient import TestClient
import httpx
import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.research_host.__main__ import build_config_from_env
from src.dalton.research_host.app import (
    DEFAULT_INTERNAL_BODY_READ_TIMEOUT_S,
    ResearchHostConfig,
    create_app,
)
from src.dalton.research_host.auth import (
    CURRENT_CALLER_HEADERS,
    CURRENT_CALLER_IDENTITY,
    CallerIdentity,
)
from src.dalton.sandbox_caller_identity import sign_caller_token

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON_DIR = REPO_ROOT / "scripts" / "dalton"
RESEARCH_RUNTIME_DIR = SCRIPTS_DALTON_DIR / "research_runtime"

for _p in (str(REPO_ROOT), str(SCRIPTS_DALTON_DIR), str(RESEARCH_RUNTIME_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import host_connectors  # noqa: E402
from host_connectors.ai_finance_internal import (  # noqa: E402
    AI_FINANCE_REPORT_REQUEST_BYTES,
    AI_FINANCE_SIGNALS_REQUEST_BYTES,
    DEFAULT_INTERNAL_REQUEST_BYTES,
)
from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from host_connectors.market_digest_internal import (  # noqa: E402
    MARKET_DIGEST_OUTPUT_SAVE_REQUEST_BYTES,
)
import researchdata_bridge as rb  # noqa: E402

MCP_TOKEN = "sandbox-mcp-token-secret"
ADMIN_TOKEN = "research-host-admin-secret"
BRIDGE_ADMIN_TOKEN = "bridge-admin-callback-secret"
OWNER_ID = "11111111-1111-4111-8111-111111111111"
OTHER_OWNER_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
THREAD_ID = "44444444-4444-4444-8444-444444444444"
EXECUTION_ID = "55555555-5555-4555-8555-555555555555"
BODY_HASH = "ab" * 32

ALL_11_ROUTES: tuple[str, ...] = (
    "/internal/market-digest/prepare",
    "/internal/market-digest/shadow-compare",
    "/internal/market-digest/read",
    "/internal/market-digest/output/get",
    "/internal/market-digest/output/save",
    "/internal/market-digest/output/finalize",
    "/internal/ai-finance/prepare",
    "/internal/ai-finance/prepare-probe",
    "/internal/ai-finance/read",
    "/internal/ai-finance/signals",
    "/internal/ai-finance/report",
)

STRICT_JSON_ROUTES: tuple[str, ...] = tuple(
    p for p in ALL_11_ROUTES if p != "/internal/ai-finance/prepare-probe"
)

ONE_MIB_ROUTES: tuple[str, ...] = (
    "/internal/market-digest/output/save",
    "/internal/ai-finance/signals",
    "/internal/ai-finance/report",
)

DEFAULT_CAP_ROUTES: tuple[str, ...] = (
    "/internal/market-digest/prepare",
    "/internal/market-digest/shadow-compare",
    "/internal/market-digest/read",
    "/internal/market-digest/output/get",
    "/internal/market-digest/output/finalize",
    "/internal/ai-finance/prepare",
    "/internal/ai-finance/prepare-probe",
    "/internal/ai-finance/read",
)


def _clean_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "dalton") -> None:
    for key in list(os.environ.keys()):
        if key.startswith("DALTON_CAP_") or key in (
            "APP_ENV",
            "DALTON_PROFILE",
            "DALTON_ENABLED",
            "DALTON_BATCH3_CONNECTORS_ENABLED",
            "DALTON_BATCH4_CONNECTORS_ENABLED",
            "DALTON_BRIDGE_MCP_MODE",
            "DALTON_RESEARCH_HOST_URL",
            "DALTON_RESEARCH_HOST_TOKEN",
            "DALTON_RESEARCH_ADMIN_TOKEN",
            "DALTON_RESEARCH_HOST_EXTRA_MODULES",
            "DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH",
            "DALTON_RESEARCH_HOST_ENV_FILE",
            "DALTON_RESEARCH_HOME",
            "DALTON_RESEARCH_CODE",
            "DALTON_BRIDGE_URL",
            "DALTON_BRIDGE_TOKEN",
            "DALTON_BRIDGE_ADMIN_TOKEN",
            "DALTON_BRIDGE_ENV_FILE",
            "DALTON_BRIDGE_USAGE_FILE",
            "DALTON_BRIDGE_SUBPROCESS_PROXY",
            "DALTON_BACKEND_INTERNAL_URL",
            "DALTON_ALPHAENGINE_OWNERSHIP_FILE",
            "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
            "DALTON_MARKET_DIGEST_STATE_ROOT",
            "DALTON_MARKET_DIGEST_PREPARE_CONFIG",
            "DALTON_MARKET_DIGEST_OUTPUT_CONFIG",
            "DALTON_MARKET_DIGEST_RUN_SH",
            "DALTON_AI_FINANCE_CONFIG",
            "DALTON_AI_FINANCE_OWNER_USER_ID",
            "DALTON_AI_FINANCE_FIRST_REPORT_DATE",
            "MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS",
            "GEMINI_API_KEY",
            "HTTP_PROXY",
            "HTTPS_PROXY",
        ):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)


def _make_host_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    capabilities_provider: Any = None,
    external_access_loader: Any = None,
    extra_env: dict[str, str] | None = None,
) -> Any:
    _clean_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", MCP_TOKEN)
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("DALTON_RESEARCH_HOST_EXTRA_MODULES", "host_connectors")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH", str(RESEARCH_RUNTIME_DIR))
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path / "research-home"))
    monkeypatch.setenv("DALTON_ALPHAENGINE_OWNERSHIP_FILE", str(tmp_path / "handoff-journal.json"))
    monkeypatch.setenv("DALTON_GUIDEPOINT_OWNERSHIP_FILE", str(tmp_path / "handoff-journal.json"))
    if extra_env:
        for k, v in extra_env.items():
            monkeypatch.setenv(k, v)
    cfg = ResearchHostConfig.from_env()
    return create_app(
        cfg,
        capabilities_provider=capabilities_provider,
        external_access_loader=external_access_loader,
    )


def _admin_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    hdrs = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
    if extra:
        hdrs.update(extra)
    return hdrs


def _make_ae_stub(observed_calls: list[dict[str, Any]]) -> Any:
    ae_stub = create_autospec(AlphaEngineConnector, instance=True)
    ae_stub.route_id = "alphaengine"
    ae_stub.required_capabilities = (CapabilityId.ALPHAENGINE,)
    ae_stub.require_all_capabilities = True
    ae_stub.external_readable = True

    async def _fake_call_tool(
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        observed_calls.append(
            {
                "tool_name": tool_name,
                "arguments": dict(arguments),
                "active_caps": active_caps,
                "caller_key": caller_key,
                "caller_identity": CURRENT_CALLER_IDENTITY.get(),
                "caller_headers": dict(CURRENT_CALLER_HEADERS.get() or {}),
            }
        )
        if tool_name == "auth_status":
            return {
                "ok": True,
                "data": {
                    "isError": False,
                    "structuredContent": {
                        "authenticated": True,
                        "status": "ready",
                    },
                },
            }
        return {
            "ok": True,
            "data": {
                "isError": False,
                "structuredContent": {
                    "results": [],
                    "total": 0,
                    "has_more": False,
                },
            },
        }

    ae_stub.call_tool.side_effect = _fake_call_tool
    ae_stub.empty_result.side_effect = lambda tool_name, arguments: {
        "ok": True,
        "status": "empty",
        "results": [],
        "result_count": 0,
    }
    return ae_stub


def _make_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    state_root: Path | None = None,
    prepare_config: Path | None = None,
    output_config: Path | None = None,
    ai_finance_config: Path | None = None,
    ai_finance_owner: str | None = None,
) -> rb.ResearchDataBridge:
    env_file = tmp_path / "bridge.env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(env_file))
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", MCP_TOKEN)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "bridge-usage.json"))
    if state_root is not None:
        monkeypatch.setenv("DALTON_MARKET_DIGEST_STATE_ROOT", str(state_root))
    else:
        monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    if prepare_config is not None:
        monkeypatch.setenv("DALTON_MARKET_DIGEST_PREPARE_CONFIG", str(prepare_config))
    else:
        monkeypatch.delenv("DALTON_MARKET_DIGEST_PREPARE_CONFIG", raising=False)
    if output_config is not None:
        monkeypatch.setenv("DALTON_MARKET_DIGEST_OUTPUT_CONFIG", str(output_config))
    else:
        monkeypatch.delenv("DALTON_MARKET_DIGEST_OUTPUT_CONFIG", raising=False)
    if ai_finance_config is not None:
        monkeypatch.setenv("DALTON_AI_FINANCE_CONFIG", str(ai_finance_config))
    else:
        monkeypatch.delenv("DALTON_AI_FINANCE_CONFIG", raising=False)
    if ai_finance_owner is not None:
        monkeypatch.setenv("DALTON_AI_FINANCE_OWNER_USER_ID", ai_finance_owner)
    else:
        monkeypatch.delenv("DALTON_AI_FINANCE_OWNER_USER_ID", raising=False)
    return rb.ResearchDataBridge(rb.BridgeConfig())


def test_official_startup_writes_host_env_to_os_environ_normalizes_dirs_and_respects_allowlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Official startup (`build_config_from_env` without `environ={}`):
    - Narrow allowlist excludes `DALTON_MARKET_DIGEST_RUN_SH`, `HTTP_PROXY`, `HTTPS_PROXY`;
    - Shared `.env` has empty `GEMINI_API_KEY=` / `DALTON_AI_FINANCE_OWNER_USER_ID=` and inherited
      `os.environ` has stale values -> `--env-file` wins in `os.environ`;
    - Keys absent from `--env-file` stay untouched (shared `.env` fallback preserved);
    - Relative `DALTON_RESEARCH_HOME` / `DALTON_RESEARCH_CODE` are normalized to absolute paths;
    - `--env-file` wins over conflicting `DALTON_RESEARCH_HOST_ENV_FILE` in `os.environ` / shared `.env`;
    - Subprocess envs carry `GEMINI_API_KEY`, normalized dirs, proxy + loopback `NO_PROXY`, and missing
      `GEMINI_API_KEY` returns `503 embedding_not_configured`.
    """
    # sync19: upstream tests/conftest.py sets PYTHON_DOTENV_DISABLED for unit runs;
    # this test reads the .env files it writes, so it turns the switch back off.
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    for excluded in ("DALTON_MARKET_DIGEST_RUN_SH", "HTTP_PROXY", "HTTPS_PROXY", "GEMINI_API_KEY"):
        assert excluded not in host_connectors.EXTRA_HOST_ENV_KEYS
    assert "DALTON_AI_FINANCE_FIRST_REPORT_DATE" in host_connectors.EXTRA_HOST_ENV_KEYS
    assert "DALTON_AI_FINANCE_FIRST_REPORT_DATE" in host_connectors.AUTOMATION_HOST_ENV_KEYS
    assert "GEMINI_API_KEY" not in host_connectors.AUTOMATION_HOST_ENV_KEYS

    orig_env = dict(os.environ)
    orig_cwd = os.getcwd()
    try:
        _clean_env(monkeypatch, app_env="dalton")
        os.chdir(tmp_path)

        rel_home = Path("rel-research-home")
        rel_code = Path("rel-research-code")
        rel_home.mkdir(parents=True)
        rel_code.mkdir(parents=True)

        md_root = tmp_path / "md-state"
        md_root.mkdir(parents=True)
        md_repo = tmp_path / "md-repo"
        md_repo.mkdir(parents=True)
        py_exe = Path(sys.executable)
        prepare_cfg_path = tmp_path / "prepare.json"
        output_cfg_path = tmp_path / "output.json"
        prepare_cfg_path.write_text("{}", encoding="utf-8")
        output_cfg_path.write_text("{}", encoding="utf-8")

        ai_root = tmp_path / "ai-state"
        ai_root.mkdir(parents=True)
        ai_cfg_path = tmp_path / "ai-finance.json"
        ai_cfg_path.write_text(
            json.dumps({"state_root": str(ai_root), "python_executable": str(py_exe)}),
            encoding="utf-8",
        )

        wrong_host_env = tmp_path / "wrong-host.env"
        wrong_host_env.write_text(
            "GEMINI_API_KEY=wrong-file-secret\nDALTON_BRIDGE_SUBPROCESS_PROXY=http://127.0.0.1:6666\n",
            encoding="utf-8",
        )
        repo_env = tmp_path / "repo.env"
        repo_env.write_text(
            "\n".join(
                [
                    "APP_ENV=dalton",
                    "DALTON_BATCH4_CONNECTORS_ENABLED=true",
                    "DALTON_BRIDGE_MCP_MODE=forward_migrated",
                    f"DALTON_RESEARCH_HOST_ENV_FILE={wrong_host_env}",
                    "GEMINI_API_KEY=",
                    "DALTON_AI_FINANCE_OWNER_USER_ID=",
                    "DALTON_AI_FINANCE_FIRST_REPORT_DATE=",
                    "DALTON_BRIDGE_SUBPROCESS_PROXY=",
                    "DALTON_BACKEND_INTERNAL_URL=http://127.0.0.1:8123",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        host_env = tmp_path / "research-host.env"
        host_env.write_text(
            "\n".join(
                [
                    "DALTON_RESEARCH_HOME=./rel-research-home",
                    "DALTON_RESEARCH_CODE=./rel-research-code",
                    f"DALTON_RESEARCH_HOST_TOKEN={MCP_TOKEN}",
                    f"DALTON_RESEARCH_ADMIN_TOKEN={ADMIN_TOKEN}",
                    f"DALTON_BRIDGE_ADMIN_TOKEN={BRIDGE_ADMIN_TOKEN}",
                    "DALTON_RESEARCH_HOST_EXTRA_MODULES=host_connectors",
                    f"DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH={RESEARCH_RUNTIME_DIR}",
                    f"DALTON_ALPHAENGINE_OWNERSHIP_FILE={tmp_path / 'handoff.json'}",
                    f"DALTON_GUIDEPOINT_OWNERSHIP_FILE={tmp_path / 'handoff.json'}",
                    f"DALTON_MARKET_DIGEST_STATE_ROOT={md_root}",
                    f"DALTON_MARKET_DIGEST_PREPARE_CONFIG={prepare_cfg_path}",
                    f"DALTON_MARKET_DIGEST_OUTPUT_CONFIG={output_cfg_path}",
                    f"DALTON_AI_FINANCE_CONFIG={ai_cfg_path}",
                    f"DALTON_AI_FINANCE_OWNER_USER_ID={OWNER_ID}",
                    "DALTON_AI_FINANCE_FIRST_REPORT_DATE=2026-11-15",
                    "GEMINI_API_KEY=host-file-gemini-key",
                    "DALTON_BRIDGE_SUBPROCESS_PROXY=http://127.0.0.1:7891",
                    "MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS=45",
                    # Disallowed keys must NOT enter os.environ
                    "DALTON_MARKET_DIGEST_RUN_SH=/tmp/ignored/run.sh",
                    "HTTP_PROXY=http://127.0.0.1:9999",
                    "HTTPS_PROXY=http://127.0.0.1:9999",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Pre-seed conflicting DALTON_RESEARCH_HOST_ENV_FILE; leave GEMINI_API_KEY unset so
        # shared `.env`'s empty `GEMINI_API_KEY=` loads into os.environ while host file's value does NOT.
        os.environ["DALTON_RESEARCH_HOST_ENV_FILE"] = str(wrong_host_env)

        cfg = build_config_from_env(env_file=str(host_env), repo_env_file=str(repo_env))

        # 1. GEMINI_API_KEY from host file MUST NOT enter os.environ (keeps `/ingest/wiki` OCR unchanged)
        assert os.environ.get("GEMINI_API_KEY", "") != "host-file-gemini-key"
        assert os.environ.get("GEMINI_API_KEY") == ""
        # Other automation keys from host file won in os.environ
        assert os.environ["DALTON_AI_FINANCE_OWNER_USER_ID"] == OWNER_ID
        assert os.environ["DALTON_AI_FINANCE_FIRST_REPORT_DATE"] == "2026-11-15"
        assert os.environ["DALTON_BRIDGE_SUBPROCESS_PROXY"] == "http://127.0.0.1:7891"
        assert os.environ["MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS"] == "45"
        # Key absent from host file stays untouched (shared .env fallback preserved)
        assert os.environ["DALTON_BACKEND_INTERNAL_URL"] == "http://127.0.0.1:8123"
        # Disallowed keys never enter os.environ
        assert "DALTON_MARKET_DIGEST_RUN_SH" not in os.environ
        assert "HTTP_PROXY" not in os.environ
        assert "HTTPS_PROXY" not in os.environ
        # Relative dir keys normalized to absolute paths
        expected_home = str((tmp_path / "rel-research-home").resolve())
        expected_code = str((tmp_path / "rel-research-code").resolve())
        assert Path(os.environ["DALTON_RESEARCH_HOME"]).is_absolute()
        assert Path(os.environ["DALTON_RESEARCH_CODE"]).is_absolute()
        assert os.environ["DALTON_RESEARCH_HOME"] == expected_home
        assert os.environ["DALTON_RESEARCH_CODE"] == expected_code
        assert cfg.data_root == Path(expected_home)
        assert cfg.code_root == Path(expected_code)
        assert cfg.host_env_file == host_env.resolve()

        # 2. Verify unmodified shared modules + child subprocess envs pick up os.environ cleanly
        from host_connectors import market_digest_internal as md_mod
        from scripts.dalton import ai_finance_signals as af_signals_mod
        from scripts.dalton import market_digest_inputs as md_inputs_mod
        from scripts.dalton import market_digest_outputs as md_outputs_mod

        prep_stub = create_autospec(md_inputs_mod.PrepareConfig, instance=True)
        prep_stub.state_root = md_root
        prep_stub.repo_root = md_repo
        prep_stub.python_executable = py_exe
        out_stub = create_autospec(md_outputs_mod.OutputConfig, instance=True)
        out_stub.input_state_root = md_root

        captured_embed_env: list[dict[str, str]] = []
        captured_signal_env: list[dict[str, str]] = []

        monkeypatch.setattr(md_mod, "_load_market_digest_prepare_config", lambda _p: prep_stub)
        monkeypatch.setattr(md_mod, "_load_market_digest_output_config", lambda _p: out_stub)
        monkeypatch.setattr(
            md_mod,
            "_call_finalize_output",
            lambda _cfg, _eid, _p, _sha, embedder: (
                embedder(["hello"], "gemini-embedding-2"),
                {"ok": True, "code": "ok"},
            )[1],
        )
        monkeypatch.setattr(
            md_mod,
            "_embed_texts",
            lambda texts, model, *, python_executable, script_path, env, **_kw: (
                captured_embed_env.append(dict(env)) or [[0.1] for _ in texts]
            ),
        )
        monkeypatch.setattr(
            af_signals_mod,
            "parse_signal_request",
            lambda _body: {
                "ok": True,
                "action": "stats",
                "owner_user_id": OWNER_ID,
                "user_id": OWNER_ID,
            },
        )
        monkeypatch.setattr(
            af_signals_mod,
            "execute_signal",
            lambda parsed, **kw: (
                captured_signal_env.append(dict(kw["child_env"]))
                or {
                    "ok": True,
                    "action": "stats",
                    "code": "ok",
                    "batch_id": "2026-12-07",
                    "profile": "ai-finance-daily",
                    "status": "ready",
                }
            ),
        )

        client = TestClient(create_app(cfg))

        fin_resp = client.post(
            "/internal/market-digest/output/finalize",
            json={"period": "AM", "automation_execution_id": EXECUTION_ID, "body_sha256": BODY_HASH},
            headers=_admin_headers(),
        )
        assert fin_resp.status_code == 200, fin_resp.text

        sig_resp = client.post(
            "/internal/ai-finance/signals",
            json={"action": "stats"},
            headers=_admin_headers(),
        )
        assert sig_resp.status_code == 200, sig_resp.text

        for child_env in (captured_embed_env[0], captured_signal_env[0]):
            assert child_env["GEMINI_API_KEY"] == "host-file-gemini-key"
            assert child_env["DALTON_RESEARCH_HOME"] == expected_home
            assert child_env["DALTON_RESEARCH_CODE"] == expected_code
            assert child_env["HTTP_PROXY"] == "http://127.0.0.1:7891"
            assert child_env["HTTPS_PROXY"] == "http://127.0.0.1:7891"
            no_proxy_hosts = {h.strip() for h in child_env.get("NO_PROXY", "").split(",") if h.strip()}
            assert {"127.0.0.1", "localhost"} <= no_proxy_hosts
            assert child_env.get("no_proxy") == child_env.get("NO_PROXY")

        # Unmodified market_digest_inputs reads shadow scan timeout & dirs from os.environ
        assert md_inputs_mod._resolve_shadow_scan_timeout_seconds(prep_stub) == 45.0
        assert md_inputs_mod._research_data_root_for_config(prep_stub) == Path(expected_home)

        # Unmodified ai_finance_access.read_ai_finance_page reads owner from os.environ
        read_resp = client.post(
            "/internal/ai-finance/read",
            json={
                "automation_execution_id": EXECUTION_ID,
                "profile": "ai-finance-daily",
                "owner_user_id": OWNER_ID,
                "batch_id": "2026-12-07",
                "resource": "manifest",
            },
            headers=_admin_headers(),
        )
        assert read_resp.status_code == 409, read_resp.text
        assert read_resp.json()["code"] == "not_found"

        # When host env file omits GEMINI_API_KEY -> `503 embedding_not_configured`
        host_env_no_key = tmp_path / "research-host-no-key.env"
        host_env_no_key.write_text(
            f"DALTON_RESEARCH_HOME={expected_home}\nDALTON_RESEARCH_ADMIN_TOKEN={ADMIN_TOKEN}\n",
            encoding="utf-8",
        )
        cfg.host_env_file = host_env_no_key.resolve()
        client_no_key = TestClient(create_app(cfg))
        fin_no_key = client_no_key.post(
            "/internal/market-digest/output/finalize",
            json={"period": "AM", "automation_execution_id": EXECUTION_ID, "body_sha256": BODY_HASH},
            headers=_admin_headers(),
        )
        assert fin_no_key.status_code == 503, fin_no_key.text
        assert fin_no_key.json()["code"] == "embedding_not_configured"
    finally:
        os.chdir(orig_cwd)
        os.environ.clear()
        os.environ.update(orig_env)


def test_build_nonarchive_subprocess_env_strips_research_host_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.dalton import bridge_subprocess_env

    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", MCP_TOKEN)
    cleaned = bridge_subprocess_env.build_nonarchive_subprocess_env(None)
    assert "DALTON_RESEARCH_HOST_TOKEN" not in cleaned


def test_existing_internal_route_keeps_original_empty_body_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing routes (e.g. `POST /internal/tracker-calendar/legacy-gws`) do NOT opt into
    the strict JSON parse gate and keep main-branch behavior on an empty body.
    """
    app = _make_host_app(tmp_path, monkeypatch)
    client = TestClient(app)

    resp = client.post(
        "/internal/tracker-calendar/legacy-gws",
        content=b"",
        headers=_admin_headers(),
    )
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"ok": False, "error": "Unsupported tracker calendar operation."}


def test_feishu_mail_callback_prefers_research_admin_token_with_bridge_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    md_root = tmp_path / "md-state"
    md_root.mkdir(parents=True)
    prepare_cfg_path = tmp_path / "prepare.json"
    prepare_cfg_path.write_text("{}", encoding="utf-8")

    app = _make_host_app(
        tmp_path,
        monkeypatch,
        extra_env={
            "DALTON_RESEARCH_ADMIN_TOKEN": ADMIN_TOKEN,
            "DALTON_BRIDGE_ADMIN_TOKEN": BRIDGE_ADMIN_TOKEN,
            "DALTON_BACKEND_INTERNAL_URL": "http://127.0.0.1:8000",
            "DALTON_MARKET_DIGEST_STATE_ROOT": str(md_root),
            "DALTON_MARKET_DIGEST_PREPARE_CONFIG": str(prepare_cfg_path),
        },
    )

    from host_connectors import market_digest_internal as md_mod
    from scripts.dalton import market_digest_inputs as md_inputs_mod

    prep_stub = create_autospec(md_inputs_mod.PrepareConfig, instance=True)
    prep_stub.state_root = md_root
    monkeypatch.setattr(md_mod, "_load_market_digest_prepare_config", lambda _p: prep_stub)

    recorded_prepare: list[dict[str, Any]] = []
    recorded_shadow: list[dict[str, Any]] = []

    def _capture_prepare(
        _config: Any,
        period: str,
        execution_id: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
        host_env_file: Path | None = None,
    ) -> dict[str, Any]:
        recorded_prepare.append(
            {
                "period": period,
                "execution_id": execution_id,
                "mail_bundle": mail_bundle,
                "backend_base_url": backend_base_url,
                "admin_token": admin_token,
                "reuse_only": reuse_only,
            }
        )
        return {"ok": True, "usable": True, "preparation_status": "ready", "period": period}

    def _capture_shadow(
        _config: Any,
        period: str,
        execution_id: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        shadow_failure: dict[str, Any] | None = None,
        host_env_file: Path | None = None,
    ) -> dict[str, Any]:
        recorded_shadow.append(
            {
                "period": period,
                "execution_id": execution_id,
                "mail_bundle": mail_bundle,
                "backend_base_url": backend_base_url,
                "admin_token": admin_token,
                "shadow_failure": shadow_failure,
            }
        )
        return {"ok": True, "code": "ok"}

    monkeypatch.setattr(md_mod, "_call_prepare_execution_inputs", _capture_prepare)
    monkeypatch.setattr(md_mod, "_call_run_shadow_compare_inputs", _capture_shadow)

    client = TestClient(app)
    feishu_prod_bundle = {
        "mode": "user_only",
        "run_mode": "production",
        "production_source": "feishu_user_only",
        "shadow_source": None,
        "ingest_backend": "feishu_user_only",
        "mail_exchange_handle": "handle-123",
        "user_mailbox": {
            "access_token": "u-tok",
            "expires_at": time.time() + 3600,
            "mailbox_id": "me",
        },
        "public_mailbox": None,
    }
    feishu_shadow_bundle = {
        "mode": "user_only",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "user_only",
        "ingest_backend": "shadow_compare_user_only",
        "mail_exchange_handle": "handle-456",
        "user_mailbox": {
            "access_token": "u-tok",
            "expires_at": time.time() + 3600,
            "mailbox_id": "me",
        },
        "public_mailbox": None,
    }

    # Inbound auth rejects DALTON_BRIDGE_ADMIN_TOKEN
    resp_bridge_tok = client.post(
        "/internal/market-digest/prepare",
        json={
            "schema_version": 2,
            "period": "AM",
            "automation_execution_id": EXECUTION_ID,
            "mail_bundle": feishu_prod_bundle,
        },
        headers={"Authorization": f"Bearer {BRIDGE_ADMIN_TOKEN}"},
    )
    assert resp_bridge_tok.status_code == 401

    # Inbound with DALTON_RESEARCH_ADMIN_TOKEN -> outbound callback prefers DALTON_RESEARCH_ADMIN_TOKEN
    resp_prep = client.post(
        "/internal/market-digest/prepare",
        json={
            "schema_version": 2,
            "period": "AM",
            "automation_execution_id": EXECUTION_ID,
            "mail_bundle": feishu_prod_bundle,
        },
        headers=_admin_headers(),
    )
    assert resp_prep.status_code == 200, resp_prep.text
    assert len(recorded_prepare) == 1
    assert recorded_prepare[0]["admin_token"] == ADMIN_TOKEN
    assert recorded_prepare[0]["admin_token"] != BRIDGE_ADMIN_TOKEN

    resp_shadow = client.post(
        "/internal/market-digest/shadow-compare",
        json={
            "schema_version": 2,
            "period": "AM",
            "automation_execution_id": EXECUTION_ID,
            "mail_bundle": feishu_shadow_bundle,
        },
        headers=_admin_headers(),
    )
    assert resp_shadow.status_code == 200, resp_shadow.text
    assert len(recorded_shadow) == 1
    assert recorded_shadow[0]["admin_token"] == ADMIN_TOKEN
    assert recorded_shadow[0]["admin_token"] != BRIDGE_ADMIN_TOKEN

    # When DALTON_RESEARCH_ADMIN_TOKEN is unset, callback token falls back to DALTON_BRIDGE_ADMIN_TOKEN
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    assert md_mod.MarketDigestInternalRoutes._mail_callback_admin_token() == BRIDGE_ADMIN_TOKEN


def test_admin_token_auth_rejects_sandbox_mcp_token_on_all_11_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _make_host_app(tmp_path, monkeypatch)
    client = TestClient(app)

    for path in ALL_11_ROUTES:
        resp_missing = client.post(path, json={})
        assert resp_missing.status_code == 401, (path, resp_missing.status_code, resp_missing.text)

        resp_mcp = client.post(
            path,
            json={},
            headers={"Authorization": f"Bearer {MCP_TOKEN}"},
        )
        assert resp_mcp.status_code == 401, (path, resp_mcp.status_code, resp_mcp.text)
        assert resp_mcp.json()["status"] == "unauthorized"

        resp_admin = client.post(path, json={}, headers=_admin_headers())
        assert resp_admin.status_code not in (401, 404), (path, resp_admin.status_code, resp_admin.text)


def test_capability_disabled_returns_403_both_at_startup_and_dynamically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enabled = {"fund_automations": True}

    def _caps_provider() -> frozenset[CapabilityId]:
        if enabled["fund_automations"]:
            return frozenset({CapabilityId.COMPANY_WIKI, CapabilityId.FUND_AUTOMATIONS})
        return frozenset({CapabilityId.COMPANY_WIKI})

    app = _make_host_app(tmp_path, monkeypatch, capabilities_provider=_caps_provider)
    client = TestClient(app)

    enabled["fund_automations"] = False
    for path in ALL_11_ROUTES:
        resp = client.post(path, json={}, headers=_admin_headers())
        assert resp.status_code == 403, (path, resp.status_code, resp.text)
        data = resp.json()
        assert data["ok"] is False
        assert data["error_code"] == "capability_disabled"

    app_off = _make_host_app(
        tmp_path / "off",
        monkeypatch,
        extra_env={"DALTON_CAP_FUND_AUTOMATIONS": "false"},
    )
    client_off = TestClient(app_off)
    for path in ALL_11_ROUTES:
        resp_off = client_off.post(path, json={}, headers=_admin_headers())
        assert resp_off.status_code == 403, (path, resp_off.status_code, resp_off.text)
        data_off = resp_off.json()
        assert data_off["ok"] is False
        assert data_off["error_code"] == "capability_disabled"


def test_draining_returns_503_on_all_11_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _make_host_app(tmp_path, monkeypatch)
    client = TestClient(app)

    drain_resp = client.post("/admin/drain", json={"draining": True}, headers=_admin_headers())
    assert drain_resp.status_code == 200
    assert drain_resp.json()["draining"] is True

    for path in ALL_11_ROUTES:
        resp = client.post(path, json={}, headers=_admin_headers())
        assert resp.status_code == 503, (path, resp.status_code, resp.text)
        data = resp.json()
        assert data["ok"] is False
        assert data["error_code"] == "service_draining"


def test_ai_finance_prepare_uses_shared_connector_admission_visibility_and_resign(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "ai-finance-state"
    state_root.mkdir(parents=True)
    cfg_file = tmp_path / "ai-finance-config.json"
    cfg_file.write_text(json.dumps({"state_root": str(state_root)}), encoding="utf-8")

    caps_state = {
        "caps": frozenset(
            {
                CapabilityId.COMPANY_WIKI,
                CapabilityId.FUND_AUTOMATIONS,
                CapabilityId.ALPHAENGINE,
            }
        )
    }
    ext_overrides: dict[str, bool] = {}

    async def _ext_loader() -> dict[str, bool]:
        return dict(ext_overrides)

    app = _make_host_app(
        tmp_path,
        monkeypatch,
        capabilities_provider=lambda: caps_state["caps"],
        external_access_loader=_ext_loader,
        extra_env={
            "DALTON_AI_FINANCE_CONFIG": str(cfg_file),
            "DALTON_AI_FINANCE_OWNER_USER_ID": OWNER_ID,
        },
    )

    observed_calls: list[dict[str, Any]] = []
    ae_stub = _make_ae_stub(observed_calls)
    app.state.runtime.registry.connectors["alphaengine"] = ae_stub

    from scripts.dalton import ai_finance_access as access_mod

    def _stub_prepare_batch(
        *,
        state_root: Path,
        scheduled_at: Any,
        started_at: Any,
        execution_id: str,
        owner_user_id: str,
        transport: Any,
    ) -> dict[str, Any]:
        auth = transport("auth_status", {"read_only": True}, 15.0)
        return {
            "ok": True,
            "code": "ok",
            "batch_id": "2026-12-07",
            "profile": "ai-finance-daily",
            "execution_id": execution_id,
            "owner_user_id": owner_user_id,
            "auth_ready": auth.get("authenticated") is True,
        }

    monkeypatch.setattr(access_mod, "prepare_ai_finance_batch", _stub_prepare_batch)

    client = TestClient(app)

    prepare_body = {
        "profile": "ai-finance-daily",
        "automation_execution_id": EXECUTION_ID,
        "owner_user_id": OWNER_ID,
        "user_id": OWNER_ID,
        "workspace_id": WORKSPACE_ID,
        "thread_id": THREAD_ID,
        "scheduled_at": "2026-12-07T07:30:00+08:00",
        "started_at": "2026-12-07T07:31:00+08:00",
    }

    # 1. Signed internal caller token -> verified internal CallerIdentity reaches AlphaEngineConnector
    caller_token = sign_caller_token(
        {
            "user": OWNER_ID,
            "workspace": WORKSPACE_ID,
            "thread": THREAD_ID,
            "run_origin": "automation",
            "tier": "internal",
        },
        exp=time.time() + 300.0,
        admin_token=ADMIN_TOKEN,
    )
    resp = client.post(
        "/internal/ai-finance/prepare",
        json=prepare_body,
        headers=_admin_headers(
            {
                "X-Dalton-Caller-Token": caller_token,
                "X-Dalton-Caller-Scope": "per-request",
            }
        ),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True
    assert resp.json()["auth_ready"] is True
    assert len(observed_calls) == 1
    call0 = observed_calls[0]
    assert call0["tool_name"] == "auth_status"
    assert CapabilityId.ALPHAENGINE in call0["active_caps"]
    assert call0["caller_key"] == f"user:{OWNER_ID}"
    cid: CallerIdentity = call0["caller_identity"]
    assert cid.verified is True
    assert cid.tier == "internal"
    assert cid.user == OWNER_ID
    assert cid.workspace == WORKSPACE_ID
    assert cid.thread == THREAD_ID
    assert cid.run_origin == "automation"
    assert call0["caller_headers"]["x-dalton-caller-scope"] == "per-request"
    assert call0["caller_headers"]["x-dalton-caller-token"]
    assert call0["caller_headers"]["x-dalton-request-timeout-ms"] == "15000"

    # 2. Missing per-request caller signature -> re-signs automation identity as tier="external"
    observed_calls.clear()
    resp_unsigned = client.post(
        "/internal/ai-finance/prepare",
        json=prepare_body,
        headers=_admin_headers(),
    )
    assert resp_unsigned.status_code == 200, resp_unsigned.text
    assert len(observed_calls) == 1
    cid_unsigned: CallerIdentity = observed_calls[0]["caller_identity"]
    assert cid_unsigned.verified is True
    assert cid_unsigned.tier == "external"
    assert cid_unsigned.is_internal_or_admin is False
    assert cid_unsigned.run_origin == "automation"
    assert cid_unsigned.user == OWNER_ID
    assert cid_unsigned.workspace == WORKSPACE_ID
    assert cid_unsigned.thread == THREAD_ID

    # 3. External source visibility disabled for alphaengine
    ext_overrides["alphaengine"] = False
    app.state.runtime.external_access.invalidate()
    observed_calls.clear()
    resp_ext_blocked = client.post(
        "/internal/ai-finance/prepare",
        json=prepare_body,
        headers=_admin_headers(),
    )
    assert resp_ext_blocked.status_code == 503, resp_ext_blocked.text
    assert resp_ext_blocked.json()["code"] == "prepare_failed"
    assert observed_calls == []

    resp_internal_ok = client.post(
        "/internal/ai-finance/prepare",
        json=prepare_body,
        headers=_admin_headers(
            {
                "X-Dalton-Caller-Token": caller_token,
                "X-Dalton-Caller-Scope": "per-request",
            }
        ),
    )
    assert resp_internal_ok.status_code == 200, resp_internal_ok.text
    assert len(observed_calls) == 1

    # 4. Live ALPHAENGINE capability disabled -> blocked
    ext_overrides.clear()
    app.state.runtime.external_access.invalidate()
    caps_state["caps"] = frozenset({CapabilityId.COMPANY_WIKI, CapabilityId.FUND_AUTOMATIONS})
    observed_calls.clear()
    resp_cap_off = client.post(
        "/internal/ai-finance/prepare",
        json=prepare_body,
        headers=_admin_headers(
            {
                "X-Dalton-Caller-Token": caller_token,
                "X-Dalton-Caller-Scope": "per-request",
            }
        ),
    )
    assert resp_cap_off.status_code == 503, resp_cap_off.text
    assert resp_cap_off.json()["code"] == "prepare_failed"
    assert observed_calls == []

    # 5. Re-enable ALPHAENGINE and verify prepare-probe invokes in-process auth_status
    caps_state["caps"] = frozenset(
        {CapabilityId.COMPANY_WIKI, CapabilityId.FUND_AUTOMATIONS, CapabilityId.ALPHAENGINE}
    )
    observed_calls.clear()
    resp_probe = client.post(
        "/internal/ai-finance/prepare-probe",
        content=b"",
        headers=_admin_headers(),
    )
    assert resp_probe.status_code == 200, resp_probe.text
    probe_data = resp_probe.json()
    assert probe_data["ok"] is True
    assert probe_data["probe"] is True
    assert probe_data["config_loaded"] is True
    assert probe_data["transport_target"] == "research_host_8951"
    assert probe_data["auth_status"] == {"authenticated": True, "status": "ready"}
    assert len(observed_calls) == 1
    assert observed_calls[0]["tool_name"] == "auth_status"
    assert observed_calls[0]["arguments"]["params"] == {"read_only": True}


def test_request_body_size_limits_1mib_and_256kib(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _make_host_app(tmp_path, monkeypatch)
    client = TestClient(app)

    assert MARKET_DIGEST_OUTPUT_SAVE_REQUEST_BYTES == 1024 * 1024
    assert AI_FINANCE_SIGNALS_REQUEST_BYTES == 1024 * 1024
    assert AI_FINANCE_REPORT_REQUEST_BYTES == 1024 * 1024
    assert DEFAULT_INTERNAL_REQUEST_BYTES == 256 * 1024
    assert DEFAULT_INTERNAL_BODY_READ_TIMEOUT_S == 15.0

    over_1mib = b" " * (1024 * 1024 + 1)
    at_1mib = b"{" + b" " * (1024 * 1024 - 2) + b"}"
    assert len(at_1mib) == 1024 * 1024
    for path in ONE_MIB_ROUTES:
        resp_over = client.post(
            path,
            content=over_1mib,
            headers=_admin_headers({"Content-Type": "application/json"}),
        )
        assert resp_over.status_code == 413, (path, resp_over.status_code, resp_over.text)
        assert resp_over.json() == {"error": f"Request body exceeds {1024 * 1024} bytes"}

        resp_at = client.post(
            path,
            content=at_1mib,
            headers=_admin_headers({"Content-Type": "application/json"}),
        )
        assert resp_at.status_code == 400, (path, resp_at.status_code, resp_at.text)

    over_256kib = b" " * (256 * 1024 + 1)
    at_256kib = b"{" + b" " * (256 * 1024 - 2) + b"}"
    assert len(at_256kib) == 256 * 1024
    for path in DEFAULT_CAP_ROUTES:
        resp_over = client.post(
            path,
            content=over_256kib,
            headers=_admin_headers({"Content-Type": "application/json"}),
        )
        assert resp_over.status_code == 413, (path, resp_over.status_code, resp_over.text)
        assert resp_over.json() == {"error": f"Request body exceeds {256 * 1024} bytes"}

        resp_at = client.post(
            path,
            content=at_256kib,
            headers=_admin_headers({"Content-Type": "application/json"}),
        )
        assert resp_at.status_code != 413, (path, resp_at.status_code, resp_at.text)


@pytest.mark.asyncio
async def test_streaming_body_early_413_and_read_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _make_host_app(tmp_path, monkeypatch)

    chunks_yielded = 0

    async def _oversized_stream() -> AsyncIterator[bytes]:
        nonlocal chunks_yielded
        for _ in range(20):
            chunks_yielded += 1
            yield b"a" * (64 * 1024)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as aclient:
        resp_chunked = await aclient.post(
            "/internal/market-digest/read",
            content=_oversized_stream(),
            headers=_admin_headers({"Content-Type": "application/json"}),
        )
    assert resp_chunked.status_code == 413, resp_chunked.text
    assert resp_chunked.json() == {"error": f"Request body exceeds {256 * 1024} bytes"}
    assert chunks_yielded <= 6, f"Expected early stream cutoff, got {chunks_yielded} chunks"

    cap, handler = app.state.runtime.registry.internal_routes[("POST", "market-digest/read")]
    handler.body_read_timeout_s = 0.05  # type: ignore[attr-defined]
    assert cap is CapabilityId.FUND_AUTOMATIONS

    async def _slow_stream() -> AsyncIterator[bytes]:
        yield b'{"period":'
        await asyncio.sleep(0.5)
        yield b'"AM"}'

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as aclient:
        resp_timeout = await aclient.post(
            "/internal/market-digest/read",
            content=_slow_stream(),
            headers=_admin_headers({"Content-Type": "application/json"}),
        )
    assert resp_timeout.status_code == 408, resp_timeout.text
    assert resp_timeout.json()["ok"] is False


def test_http_json_parse_errors_match_legacy_bridge_and_prepare_probe_allows_blank_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _make_host_app(tmp_path, monkeypatch)
    client = TestClient(app)

    bad_payloads: tuple[bytes, ...] = (
        b"",
        b"   \n\t ",
        b"{not-valid-json",
        b"[1, 2, 3]",
        b'"just-a-string"',
        b"123",
        b"null",
    )
    for path in STRICT_JSON_ROUTES:
        for raw in bad_payloads:
            resp = client.post(
                path,
                content=raw,
                headers=_admin_headers({"Content-Type": "application/json"}),
            )
            assert resp.status_code == 400, (path, raw, resp.status_code, resp.text)
            assert resp.json() == {"ok": False, "error": "Parse error"}, (path, raw, resp.json())

    for blank in (b"", b"   \n\t "):
        resp_blank = client.post(
            "/internal/ai-finance/prepare-probe",
            content=blank,
            headers=_admin_headers(),
        )
        assert resp_blank.status_code == 503, (blank, resp_blank.status_code, resp_blank.text)
        assert resp_blank.json()["code"] == "not_configured"

    for invalid in (b"{bad", b"[1, 2]", b'"str"', b"42"):
        resp_bad = client.post(
            "/internal/ai-finance/prepare-probe",
            content=invalid,
            headers=_admin_headers({"Content-Type": "application/json"}),
        )
        assert resp_bad.status_code == 400, (invalid, resp_bad.status_code, resp_bad.text)
        assert resp_bad.json() == {"ok": False, "error": "Parse error"}


def test_parity_with_legacy_bridge_market_digest_and_ai_finance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    md_root = tmp_path / "md-state"
    md_root.mkdir(parents=True)
    ai_root = tmp_path / "ai-state"
    ai_root.mkdir(parents=True)
    ai_cfg = tmp_path / "ai-config.json"
    ai_cfg.write_text(json.dumps({"state_root": str(ai_root)}), encoding="utf-8")

    batch_dir = md_root / "AM" / "2026-12-07"
    batch_dir.mkdir(parents=True)
    input_text = "# Market Digest AM 2026-12-07\nTest item line.\n"
    (batch_dir / "input.md").write_text(input_text, encoding="utf-8")
    input_sha = hashlib.sha256(input_text.encode("utf-8")).hexdigest()
    (batch_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema": "market-digest-batch/v1",
                "period": "AM",
                "date": "2026-12-07",
                "batch_id": "AM/2026-12-07",
                "input_file": "input.md",
                "hashes": {"input_sha256": input_sha},
            }
        ),
        encoding="utf-8",
    )

    app = _make_host_app(
        tmp_path,
        monkeypatch,
        extra_env={
            "DALTON_MARKET_DIGEST_STATE_ROOT": str(md_root),
            "DALTON_AI_FINANCE_CONFIG": str(ai_cfg),
            "DALTON_AI_FINANCE_OWNER_USER_ID": OWNER_ID,
        },
    )
    bridge = _make_bridge(
        tmp_path,
        monkeypatch,
        state_root=md_root,
        ai_finance_config=ai_cfg,
        ai_finance_owner=OWNER_ID,
    )
    client = TestClient(app)

    md_cases: list[tuple[str, dict[str, Any], Any]] = [
        (
            "/internal/market-digest/read",
            {"period": "AM", "date": "2026-12-07", "offset": 0, "max_chars": 500},
            bridge.handle_market_digest_read,
        ),
        (
            "/internal/market-digest/read",
            {"period": "INVALID", "date": "2026-12-07"},
            bridge.handle_market_digest_read,
        ),
        (
            "/internal/market-digest/prepare",
            {"period": "AM", "automation_execution_id": "not-a-uuid"},
            bridge.handle_market_digest_prepare,
        ),
        (
            "/internal/market-digest/output/save",
            {"period": "AM", "automation_execution_id": EXECUTION_ID, "markdown": "# hi"},
            lambda body: bridge.handle_market_digest_output("save", body),
        ),
        (
            "/internal/market-digest/output/finalize",
            {"period": "AM", "automation_execution_id": EXECUTION_ID, "body_sha256": "bad-hash"},
            lambda body: bridge.handle_market_digest_output("finalize", body),
        ),
    ]
    for path, body, bridge_fn in md_cases:
        bridge_status, bridge_payload = asyncio.run(bridge_fn(dict(body)))
        host_resp = client.post(path, json=body, headers=_admin_headers())
        assert host_resp.status_code == bridge_status, (path, body, host_resp.status_code, bridge_status)
        assert host_resp.json() == bridge_payload, (path, body, host_resp.json(), bridge_payload)

    ai_cases: list[tuple[str, dict[str, Any], Any]] = [
        (
            "/internal/ai-finance/prepare",
            {
                "profile": "ai-finance-daily",
                "automation_execution_id": EXECUTION_ID,
                "owner_user_id": OTHER_OWNER_ID,
                "user_id": OTHER_OWNER_ID,
                "workspace_id": WORKSPACE_ID,
                "thread_id": THREAD_ID,
                "scheduled_at": "2026-12-07T07:30:00+08:00",
                "started_at": "2026-12-07T07:31:00+08:00",
            },
            bridge.handle_ai_finance_prepare,
        ),
        (
            "/internal/ai-finance/read",
            {
                "automation_execution_id": EXECUTION_ID,
                "profile": "ai-finance-daily",
                "owner_user_id": OWNER_ID,
                "batch_id": "2026-12-07",
                "resource": "manifest",
            },
            bridge.handle_ai_finance_read,
        ),
        (
            "/internal/ai-finance/read",
            {"profile": "wrong-profile", "owner_user_id": OWNER_ID},
            bridge.handle_ai_finance_read,
        ),
        (
            "/internal/ai-finance/signals",
            {"action": "unknown_action"},
            bridge.handle_ai_finance_signals,
        ),
        (
            "/internal/ai-finance/report",
            {
                "action": "get",
                "profile": "ai-finance-daily",
                "automation_execution_id": EXECUTION_ID,
                "owner_user_id": OTHER_OWNER_ID,
                "user_id": OTHER_OWNER_ID,
                "date": "2026-12-07",
            },
            bridge.handle_ai_finance_report,
        ),
    ]
    for path, body, bridge_fn in ai_cases:
        bridge_status, bridge_payload = asyncio.run(bridge_fn(dict(body)))
        host_resp = client.post(path, json=body, headers=_admin_headers())
        assert host_resp.status_code == bridge_status, (path, body, host_resp.status_code, bridge_status)
        assert host_resp.json() == bridge_payload, (path, body, host_resp.json(), bridge_payload)


def test_digest_child_env_gets_gemini_key_from_host_file_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prepare / shadow / TMTB children get the host-file key; the host process does not."""
    from host_connectors import market_digest_internal as mdi

    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-token-should-not-leak")
    host_env = tmp_path / "research-host.env"
    host_env.write_text("GEMINI_API_KEY=host-file-key\n", encoding="utf-8")

    builder = mdi._host_gemini_env_builder(host_env)
    child = builder(None, allow_keys=("GEMINI_API_KEY",), repo_root=tmp_path)

    assert child.get("GEMINI_API_KEY") == "host-file-key"
    assert "DALTON_RESEARCH_HOST_TOKEN" not in child
    assert os.environ.get("GEMINI_API_KEY") == ""
