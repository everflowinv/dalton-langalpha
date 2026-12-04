"""Unit tests for public CI log & artifact secret scanning (Item 4).

Covers:
1. ``scripts/dalton/ci/scan_ci_logs.py`` scanning all uploadable logs (including
   ``tee`` check-output logs, compose logs, reports, and gzipped logs) against
   ALL secret values in ``.env`` AND one-time runtime tokens, reporting ONLY
   filenames and key names (never secret values), and exiting non-zero to block upload.
2. Fail-closed ``--require-secrets`` behavior vs early-failure (no secret files yet).
3. ``.github/workflows/standalone-core-e2e.yml`` wiring of shared
   ``STANDALONE_RUNTIME_SECRETS_FILE``, pre-upload scanner step, and upload gate.
4. ``tests/standalone/checks/_lib.py`` recording generated ``LANGALPHA_OWNER_SECRET``
   and scanning extra secret-named keys in ``.env``.
"""

from __future__ import annotations

import gzip
import json
import re
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from urllib.parse import quote

import pytest
import yaml

from scripts.dalton.ci import scan_ci_logs
from tests.standalone.checks import _lib, b4_local_auth

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW_PATH = REPO_ROOT / ".github/workflows/standalone-core-e2e.yml"
RUN_CHECKS_SH = REPO_ROOT / "tests/standalone/run_checks.sh"


def test_ci_log_scanner_catches_all_env_secrets_and_runtime_tokens_without_printing_values(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env_file = tmp_path / ".env"
    db_pass = "db_secret_pass_987654321"
    asr_tok = "asr_transcription_tok_abcdef123456"
    custom_api_key = "sk-custom-vendor-secret-key-000111"
    redis_url_pass = "redis_url_secret_xyz987654"
    env_file.write_text(
        "APP_ENV=core\n"
        "DOMAIN=localhost\n"
        "STORAGE_KEY_PREFIX=my-non-secret-prefix-12345\n"
        "DALTON_AUTH_COOKIE_SECURE=false\n"
        f"DB_PASSWORD={db_pass}\n"
        f"DALTON_TRANSCRIPTION_TOKEN={asr_tok}\n"
        f'export CUSTOM_VENDOR_API_KEY="{custom_api_key}" # inline comment\n'
        f"REDIS_URL=redis://:{redis_url_pass}@redis:6379/0\n",
        encoding="utf-8",
    )

    rt_file = tmp_path / "runtime-secrets.jsonl"
    access_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MSJ9.sig_one_time_jwt_999"
    ws_ticket = "ws+ticket/with=special!chars9876"
    smoke_pass = "SmokeAdmin!fedcba9876543210"
    rt_file.write_text(
        json.dumps({"label": "LOCAL_ACCESS_TOKEN", "value": access_tok})
        + "\n"
        + json.dumps({"label": "LOCAL_WS_TICKET", "value": ws_ticket})
        + "\n"
        + json.dumps({"label": "CUSTOMER_SMOKE_ADMIN_PASSWORD", "value": smoke_pass})
        + "\n",
        encoding="utf-8",
    )

    artifacts_dir = tmp_path / "standalone-artifacts"
    artifacts_dir.mkdir()
    # Clean files + non-secret prefix + excluded .dump file containing secret bytes
    (artifacts_dir / "release-scan-report.txt").write_text(
        "status: PASS\nprefix=my-non-secret-prefix-12345\n", encoding="utf-8"
    )
    (artifacts_dir / "check-output-oss.txt").write_text(
        "[b1] PASS (0 secrets printed)\n", encoding="utf-8"
    )
    (artifacts_dir / "check-output-local.txt").write_text(
        "[b4] PASS (values redacted)\n", encoding="utf-8"
    )
    (artifacts_dir / "compose-logs-local.txt").write_text(
        "backend | ready\n", encoding="utf-8"
    )
    (artifacts_dir / "baseline-b1-oss.dump").write_bytes(db_pass.encode("utf-8"))

    # 1. Clean artifacts pass with exit 0
    rc_clean = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts_dir),
            "--env-file",
            str(env_file),
            "--runtime-secrets-file",
            str(rt_file),
            "--exclude-glob",
            "*.dump",
            "--require-secrets",
        ]
    )
    assert rc_clean == 0
    clean_out = capsys.readouterr()
    assert "0 leaks found" in clean_out.out
    assert clean_out.err == ""

    # 2. Inject leaked .env secrets (including extra key & URL password) and runtime tokens
    #    (including raw access token, URL-encoded WS ticket, and gzipped log) into tee/compose logs
    (artifacts_dir / "check-output-oss.txt").write_text(
        f"tee output leaked token={asr_tok} and custom={custom_api_key}\n",
        encoding="utf-8",
    )
    (artifacts_dir / "check-output-local.txt").write_text(
        f"Bearer {access_tok}\nGET /ws?ticket={quote(ws_ticket, safe='')}\n",
        encoding="utf-8",
    )
    (artifacts_dir / "compose-logs-local.txt").write_text(
        f"redis auth err {redis_url_pass} smoke={smoke_pass}\n",
        encoding="utf-8",
    )
    (artifacts_dir / "extra.log.gz").write_bytes(
        gzip.compress(f"compressed leak {db_pass}\n".encode("utf-8"))
    )

    rc_leak = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts_dir),
            "--env-file",
            str(env_file),
            "--runtime-secrets-file",
            str(rt_file),
            "--exclude-glob",
            "*.dump",
            "--require-secrets",
        ]
    )
    assert rc_leak == 1
    leak_out = capsys.readouterr()
    assert leak_out.out == ""
    err = leak_out.err

    # Must list every offending filename + key name
    assert "check-output-oss.txt: DALTON_TRANSCRIPTION_TOKEN" in err
    assert "check-output-oss.txt: CUSTOM_VENDOR_API_KEY" in err
    assert "check-output-local.txt: LOCAL_ACCESS_TOKEN" in err
    assert "check-output-local.txt: LOCAL_WS_TICKET" in err
    assert "compose-logs-local.txt: REDIS_URL:password" in err
    assert "compose-logs-local.txt: CUSTOMER_SMOKE_ADMIN_PASSWORD" in err
    assert "extra.log.gz: DB_PASSWORD" in err
    # Excluded .dump must not be reported
    assert "baseline-b1-oss.dump" not in err

    # CRITICAL: ZERO secret values may appear anywhere in stdout or stderr!
    for secret_val in (
        db_pass,
        asr_tok,
        custom_api_key,
        redis_url_pass,
        access_tok,
        ws_ticket,
        quote(ws_ticket, safe=""),
        smoke_pass,
    ):
        assert secret_val not in err
        assert secret_val not in leak_out.out


def test_ci_log_scanner_require_secrets_fail_closed_vs_early_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    artifacts_dir = tmp_path / "artifacts"
    artifacts_dir.mkdir()
    (artifacts_dir / "release-scan-report.txt").write_text("report ok\n", encoding="utf-8")

    # Early failure before any .env or runtime secrets file exists -> passes cleanly
    rc_early = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts_dir),
            "--env-file",
            str(tmp_path / "nonexistent.env"),
            "--runtime-secrets-file",
            str(tmp_path / "nonexistent.jsonl"),
            "--require-secrets",
        ]
    )
    assert rc_early == 0
    capsys.readouterr()

    # Existing .env with 0 parseable secrets + --require-secrets -> fail closed (exit 2)
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("APP_ENV=core\nDOMAIN=localhost\n", encoding="utf-8")
    rc_empty = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts_dir),
            "--env-file",
            str(empty_env),
            "--require-secrets",
        ]
    )
    assert rc_empty == 2
    assert "0 secret values were loaded" in capsys.readouterr().err


_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_FUNC_DEF_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\(\)\s*\{$")
_REDIRECT_RE = re.compile(r"(?:>>?\s*[^\s]+.*2>&1|2>&1\s*>>?\s*[^\s]+|>>\s*\"\$\{GITHUB_OUTPUT\}\"|>\s*/dev/null\s+2>&1)")


def _extract_logical_bash_lines(script: str) -> list[str]:
    """Join backslash-continued lines and strip heredoc bodies (keeping the opener line)."""
    out: list[str] = []
    heredoc_delim: str | None = None
    buf = ""
    for raw in script.splitlines():
        if heredoc_delim is not None:
            if raw.strip() == heredoc_delim:
                heredoc_delim = None
            continue
        stripped = raw.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buf = (buf + " " + stripped[:-1].strip()).strip()
            continue
        line = (buf + " " + stripped).strip() if buf else stripped
        buf = ""
        out.append(line)
        m = re.search(r"(?:^|\s)<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?\s*$", line)
        if m:
            heredoc_delim = m.group(1)
    if buf:
        out.append(buf)
    return out


def _assert_workflow_has_no_raw_command_stdout(steps: list[dict[str, Any]]) -> None:
    """R3 Item 2 static check: no command in any workflow `run:` block may emit raw
    unfiltered output directly to public Job stdout (only status echo lines, silent
    control/plumbing ops, `run_checks.sh`, and `scan_ci_logs.py` may write to stdout)."""
    silent_prefixes = (
        "set ",
        "mkdir ",
        "cd ",
        "export ",
        "test ",
        "rm ",
        "trap ",
        "sleep ",
        "exit ",
        "echo ",
        "if [[",
        "if ! ",
        "elif ",
        "else",
        "fi",
        "for ",
        "done",
        "break",
        "(",
        ")",
        ": ",
        "collect_customer_logs",
        "cleanup_customer_stack",
    )
    for step in steps:
        run_script = step.get("run")
        if not isinstance(run_script, str):
            continue
        step_name = str(step.get("name") or "<unnamed>")
        lines = _extract_logical_bash_lines(run_script)

        # Pair every `{` group block with its closing `}` line so we know whether the
        # entire block is redirected (e.g. `{ ... } > "${LOG}" 2>&1`).
        stack: list[int] = []
        redirected_ranges: list[tuple[int, int]] = []
        func_close_indices: set[int] = set()
        for idx, line in enumerate(lines):
            if line == "{":
                stack.append(idx)
            elif _FUNC_DEF_RE.match(line):
                stack.append(-(idx + 1))  # negative marks function body
            elif line.startswith("}"):
                assert stack, f"[{step_name}] unmatched '}}' at line: {line}"
                opener = stack.pop()
                if opener < 0:
                    func_close_indices.add(idx)
                else:
                    assert _REDIRECT_RE.search(line), (
                        f"[{step_name}] command group block is NOT redirected to a log file: {line}"
                    )
                    redirected_ranges.append((opener, idx))

        def _inside_redirected_group(i: int) -> bool:
            return any(start <= i <= end for start, end in redirected_ranges)

        for idx, line in enumerate(lines):
            if _inside_redirected_group(idx) or idx in func_close_indices:
                continue
            if _FUNC_DEF_RE.match(line) or _ASSIGN_RE.match(line):
                continue
            if line in ("else", "fi", "done", "break", "(", ")"):
                continue
            # Status-only echo lines & approved runners (each independently verified)
            if line.startswith("echo "):
                continue
            if "tests/standalone/run_checks.sh" in line or "scripts/dalton/ci/scan_ci_logs.py" in line:
                continue
            # Readiness `if ... && ...; then` must redirect every probed command
            if line.startswith("if ") and "&&" in line:
                segments = [seg.strip() for seg in line[3:].split(";")[0].split("&&")]
                for seg in segments:
                    assert ">/dev/null 2>&1" in seg or _REDIRECT_RE.search(seg), (
                        f"[{step_name}] unredirected readiness probe command: {seg}"
                    )
                continue
            if line.startswith("if ! "):
                cond = line[5:].split(";")[0].strip()
                assert ">/dev/null 2>&1" in cond or _REDIRECT_RE.search(cond), (
                    f"[{step_name}] unredirected conditional command: {line}"
                )
                continue
            if any(line.startswith(pfx) for pfx in silent_prefixes):
                continue
            # Any other external command MUST redirect both stdout and stderr to a file or /dev/null
            assert _REDIRECT_RE.search(line), (
                f"[{step_name}] external command writes raw output to public Job stdout: {line}"
            )


def test_standalone_core_e2e_workflow_scans_tee_logs_and_runtime_tokens_before_upload() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    job = workflow["jobs"]["standalone-core-e2e"]

    # Shared runtime secrets sidecar file configured at job level outside artifacts dir
    rt_file = str(job.get("env", {}).get("STANDALONE_RUNTIME_SECRETS_FILE") or "")
    assert rt_file
    assert "/tmp/standalone-artifacts" not in rt_file

    steps = job["steps"]
    # R3 Item 2: Static assertion across EVERY step in the workflow YAML
    _assert_workflow_has_no_raw_command_stdout(steps)

    scan_idx = next(i for i, s in enumerate(steps) if s.get("id") == "secret_scan")
    upload_idx = next(
        i for i, s in enumerate(steps) if str(s.get("uses") or "").startswith("actions/upload-artifact@")
    )
    assert scan_idx < upload_idx

    scan_step = steps[scan_idx]
    assert scan_step.get("if") == "always()"
    scan_run = str(scan_step.get("run") or "")
    assert "scripts/dalton/ci/scan_ci_logs.py" in scan_run
    assert "--artifacts-dir /tmp/standalone-artifacts" in scan_run
    assert "--env-file /tmp/dalton-core-dist/.env" in scan_run
    assert "--env-file /tmp/dalton-core-customer-dist/.env" in scan_run
    assert '--runtime-secrets-file "${STANDALONE_RUNTIME_SECRETS_FILE}"' in scan_run
    assert "--require-secrets" in scan_run
    # R3 Item 5: Scan and upload share the exact same verified file manifest
    assert '--manifest-out "${UPLOAD_MANIFEST}"' in scan_run
    assert '--stage-dir "${VERIFIED_STAGE_DIR}"' in scan_run
    assert "upload_paths<<" in scan_run

    upload_step = steps[upload_idx]
    assert "steps.secret_scan.outcome == 'success'" in str(upload_step.get("if") or "")
    assert "steps.secret_scan.outputs.upload_paths" in str(upload_step.get("with", {}).get("path") or "")

    # Customer smoke step records its one-time admin password, refresh cookie, & access token,
    # and writes compose build/up/down/logs + smoke output to artifact files (never public Job log).
    smoke_step = next(s for s in steps if "customer release tarball" in str(s.get("name") or "").lower())
    smoke_run = str(smoke_step.get("run") or "")
    assert "CUSTOMER_SMOKE_ADMIN_PASSWORD" in smoke_run
    assert "CUSTOMER_SMOKE_REFRESH_COOKIE" in smoke_run
    assert "CUSTOMER_SMOKE_ACCESS_TOKEN" in smoke_run
    assert "dalton_refresh_token" in smoke_run
    assert "/tmp/standalone-artifacts/compose-build-customer-smoke.txt" in smoke_run
    assert "/tmp/standalone-artifacts/compose-up-customer-smoke.txt" in smoke_run
    assert "/tmp/standalone-artifacts/compose-logs-customer-smoke.txt" in smoke_run
    assert "/tmp/standalone-artifacts/check-output-customer-smoke.txt" in smoke_run
    assert "collect_customer_logs()" in smoke_run
    assert '> "${CUSTOMER_COMPOSE_LOG}" 2>&1' in smoke_run
    assert '> "${CUSTOMER_BUILD_LOG}" 2>&1' in smoke_run
    assert '> "${CUSTOMER_UP_LOG}" 2>&1' in smoke_run
    assert '>"${CUSTOMER_SMOKE_LOG}" 2>&1' in smoke_run
    assert "tee " not in smoke_run

    # run_checks.sh must NOT use `tee` or leave raw compose up/down/exec stdout on Job log
    run_checks_text = RUN_CHECKS_SH.read_text(encoding="utf-8")
    assert "| tee" not in run_checks_text
    assert '>> "$check_output_log" 2>&1' in run_checks_text
    assert "run_compose_logged()" in run_checks_text
    assert '>> "$ops_log" 2>&1' in run_checks_text
    assert '>"$probe_out_tmp" 2>>"$probe_log"' in run_checks_text
    assert 'actual \'${actual_mode}\'' not in run_checks_text
    assert 'actual \'${validated_mode}\'' in run_checks_text

    # Every bash run block in standalone-core-e2e.yml must pass `bash -n`
    for step in steps:
        run_script = step.get("run")
        if not isinstance(run_script, str):
            continue
        proc = subprocess.run(
            ["/bin/bash", "-n"],
            input=run_script,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, f"bash -n failed for step {step.get('name')!r}: {proc.stderr}"


def test_ci_log_scanner_uses_interpolated_dotenv_values_and_blocks_on_parse_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R2 Item 7: Scanner must use python-dotenv expanded values in its vocabulary,
    and block upload (exit 2, filename + key name only, never values) whenever any
    expected credential source exists yet fails to parse — even if another source succeeded."""
    # 7a. Interpolated values from .env (${VAR} and ${VAR:-default}) are detected in logs
    env_interp = tmp_path / "interp.env"
    base_part = "SecretBasePart987654"
    default_part = "DefaultFallbackSecret321"
    env_interp.write_text(
        f"RAW_SHARED_PART={base_part}\n"
        'DB_PASSWORD="prefix-${RAW_SHARED_PART}-suffix"\n'
        f"API_SECRET=${{UNSET_CI_SCAN_VAR_XYZ:-{default_part}}}\n"
        "DATABASE_URL=postgresql://dalton:${RAW_SHARED_PART}@postgres:5432/dalton\n",
        encoding="utf-8",
    )
    expanded_db_pass = f"prefix-{base_part}-suffix"

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "check-output-local.txt").write_text(
        f"leaked expanded={expanded_db_pass} and fallback={default_part}\n",
        encoding="utf-8",
    )

    rc_hit = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts),
            "--env-file",
            str(env_interp),
            "--require-secrets",
        ]
    )
    assert rc_hit == 1
    out_hit = capsys.readouterr()
    assert out_hit.out == ""
    assert "check-output-local.txt: DB_PASSWORD" in out_hit.err
    assert "check-output-local.txt: API_SECRET" in out_hit.err
    assert expanded_db_pass not in out_hit.err
    assert base_part not in out_hit.err
    assert default_part not in out_hit.err

    # 7b. Existing broken .env blocks upload (exit 2) even when ANOTHER .env parsed cleanly!
    (artifacts / "check-output-local.txt").write_text("clean log line\n", encoding="utf-8")
    broken_secret = "BROKEN_UNCLOSED_CREDENTIAL_444555"
    broken_env = tmp_path / "broken.env"
    broken_env.write_text(
        "APP_ENV=core\n"
        f'DB_PASSWORD="{broken_secret}\n',
        encoding="utf-8",
    )
    rc_broken_env = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts),
            "--env-file",
            str(env_interp),
            "--env-file",
            str(broken_env),
            "--require-secrets",
        ]
    )
    assert rc_broken_env == 2
    err_broken = capsys.readouterr().err
    assert "broken.env: DB_PASSWORD" in err_broken
    assert broken_secret not in err_broken

    # 7c. Existing broken runtime-secrets file blocks upload (exit 2) even when .env parsed cleanly!
    broken_rt_secret = "BROKEN_RUNTIME_TOKEN_999000"
    broken_rt = tmp_path / "runtime-secrets.jsonl"
    broken_rt.write_text(
        f'{{"label": "CUSTOMER_SMOKE_ACCESS_TOKEN", "value": "{broken_rt_secret}\n',
        encoding="utf-8",
    )
    rc_broken_rt = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts),
            "--env-file",
            str(env_interp),
            "--runtime-secrets-file",
            str(broken_rt),
            "--require-secrets",
        ]
    )
    assert rc_broken_rt == 2
    err_rt = capsys.readouterr().err
    assert "runtime-secrets.jsonl: CUSTOMER_SMOKE_ACCESS_TOKEN" in err_rt
    assert broken_rt_secret not in err_rt


def test_standalone_lib_records_owner_secret_and_scans_extra_env_secret_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rt_file = tmp_path / "rt.jsonl"
    monkeypatch.setenv(_lib.RUNTIME_SECRETS_ENV_VAR, str(rt_file))

    env_file = tmp_path / ".env"
    extra_secret = "transcription_secret_value_0123456789"
    env_file.write_text(
        f"APP_ENV=core\nDALTON_TRANSCRIPTION_TOKEN={extra_secret}\n",
        encoding="utf-8",
    )
    _lib.ensure_oss_owner_secret(env_file)

    recorded = _lib.load_runtime_secrets(rt_file)
    owner_entries = [v for k, v in recorded if k == _lib.OWNER_SECRET_ENV_KEY]
    assert len(owner_entries) == 1
    owner_val = owner_entries[0]
    assert len(owner_val) == 64

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "check-output-oss.txt").write_text(
        f"leaked extra={extra_secret} owner={owner_val}\n",
        encoding="utf-8",
    )
    leaks = _lib.scan_artifacts_for_secrets(artifacts, env_file, runtime_secrets_path=rt_file)
    assert "check-output-oss.txt: leaked DALTON_TRANSCRIPTION_TOKEN" in leaks
    assert f"check-output-oss.txt: leaked {_lib.OWNER_SECRET_ENV_KEY}" in leaks
    assert all(extra_secret not in hit and owner_val not in hit for hit in leaks)


def test_customer_smoke_refresh_cookie_and_b4_share_token_block_upload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R3 Item 4:
    1. Customer bootstrap refresh cookie (`CUSTOMER_SMOKE_REFRESH_COOKIE`) is extracted from
       Set-Cookie headers, recorded immediately, and blocks upload when leaked in logs.
    2. B4 share token (`LOCAL_SHARE_TOKEN`) is recorded immediately on generation, blocks
       upload when leaked in logs, and stop-share failure assertions never dump the full
       share response or share token."""
    rt_file = tmp_path / "runtime-secrets.jsonl"
    monkeypatch.setenv(_lib.RUNTIME_SECRETS_ENV_VAR, str(rt_file))

    # 4a. Execute the exact Set-Cookie extractor embedded in standalone-core-e2e.yml
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    smoke_step = next(
        s
        for s in workflow["jobs"]["standalone-core-e2e"]["steps"]
        if "customer release tarball" in str(s.get("name") or "").lower()
    )
    smoke_run = str(smoke_step["run"])
    m = re.search(
        r"def extract_cookie_values\(.*?\n(?=\s*def read_env_key)",
        smoke_run,
        re.DOTALL,
    )
    assert m is not None, "extract_cookie_values missing from customer smoke script"
    # Dedent and exec only the pure helper function
    fn_lines = m.group(0).splitlines()
    min_indent = min(len(ln) - len(ln.lstrip(" ")) for ln in fn_lines if ln.strip())
    fn_src = "\n".join(ln[min_indent:] for ln in fn_lines)
    ns: dict[str, Any] = {"re": re}
    exec(fn_src, ns)

    refresh_cookie_val = "rc_smoke_bootstrap_secret_abcdef0123456789"
    set_cookies = [
        f"dalton_refresh_token={refresh_cookie_val}; Path=/; HttpOnly; SameSite=Lax; Expires=Wed, 01 Dec 2027 00:00:00 GMT"
    ]
    extracted = ns["extract_cookie_values"](set_cookies, "dalton_refresh_token")
    assert extracted == [refresh_cookie_val]
    _lib.record_runtime_secret("CUSTOMER_SMOKE_REFRESH_COOKIE", extracted[0])

    artifacts_rc = tmp_path / "artifacts-rc"
    artifacts_rc.mkdir()
    (artifacts_rc / "compose-logs-customer-smoke.txt").write_text(
        f"backend | Set-Cookie: dalton_refresh_token={refresh_cookie_val}; HttpOnly\n",
        encoding="utf-8",
    )
    rc_cookie_hit = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts_rc),
            "--runtime-secrets-file",
            str(rt_file),
            "--require-secrets",
        ]
    )
    assert rc_cookie_hit == 1
    cookie_out = capsys.readouterr()
    assert cookie_out.out == ""
    assert "compose-logs-customer-smoke.txt: CUSTOMER_SMOKE_REFRESH_COOKIE" in cookie_out.err
    assert refresh_cookie_val not in cookie_out.err

    # 4b. Drive b4_local_auth._check_external_member_permissions with a simulated stop-share
    #     regression where the backend still returns the old share_token in the response body.
    rt_file_b4 = tmp_path / "runtime-secrets-b4.jsonl"
    monkeypatch.setenv(_lib.RUNTIME_SECRETS_ENV_VAR, str(rt_file_b4))

    seeded_token_holder: list[str] = []

    def _fake_psql_exec(sql: str) -> str:
        tok_match = re.search(r"share_token\s*=\s*'([^']+)'", sql)
        if tok_match:
            seeded_token_holder.append(tok_match.group(1))
        return ""

    ctx = create_autospec(_lib.ComposeContext, instance=True)
    ctx.edge_url = "http://127.0.0.1:8088"
    ctx.psql_query.side_effect = ["tid-admin-1", "tid-ext-1"]
    ctx.psql_exec.side_effect = _fake_psql_exec

    def _fake_http(
        method: str,
        url: str,
        *,
        headers: Any = None,
        json_body: Any = None,
        data: Any = None,
        timeout: float = 30.0,
    ) -> _lib.HttpResponse:
        _ = headers, data, timeout
        if url.endswith("/api/v1/dalton/credentials/status"):
            return _lib.HttpResponse(
                200,
                {},
                json.dumps(
                    {"caller_tier": "external", "auth_mode": "local", "can_invite": False}
                ).encode("utf-8"),
            )
        if "/audience" in url:
            return _lib.HttpResponse(
                403,
                {},
                json.dumps({"detail": {"code": "external_member_forbidden"}}).encode("utf-8"),
            )
        if method == "POST" and url.endswith("/api/v1/workspaces"):
            return _lib.HttpResponse(
                201,
                {},
                json.dumps({"workspace_id": "ws-ext-1"}).encode("utf-8"),
            )
        if "/threads/tid-admin-1" in url:
            return _lib.HttpResponse(404, {}, b'{"detail":"not found"}')
        if url.endswith("/threads/tid-ext-1") or url.endswith("/threads/tid-ext-1/status"):
            return _lib.HttpResponse(200, {}, b'{"ok":true}')
        if url.endswith("/threads/tid-ext-1/share") and method == "POST":
            if isinstance(json_body, dict) and json_body.get("is_shared") is True:
                # Lane 191: external members may create a public text-only share;
                # an organization-audience share is still refused.
                audience = (json_body.get("permissions") or {}).get("audience")
                if audience == "organization":
                    return _lib.HttpResponse(
                        403,
                        {},
                        json.dumps({"detail": {"code": "external_member_forbidden"}}).encode("utf-8"),
                    )
                return _lib.HttpResponse(
                    200,
                    {},
                    json.dumps(
                        {
                            "is_shared": True,
                            "share_token": "pubtok",
                            "permissions": {
                                "allow_files": False,
                                "allow_download": False,
                                "audience": "public",
                            },
                        }
                    ).encode("utf-8"),
                )
            # Simulated regression: stop-share response erroneously retains share_token!
            leaked_tok = seeded_token_holder[0]
            return _lib.HttpResponse(
                200,
                {},
                json.dumps(
                    {
                        "is_shared": False,
                        "share_token": leaked_tok,
                        "permissions": {"audience": "public"},
                    }
                ).encode("utf-8"),
            )
        if "/api/v1/public/shared/" in url:
            return _lib.HttpResponse(
                200,
                {},
                json.dumps({"thread_id": "tid-ext-1"}).encode("utf-8"),
            )
        raise AssertionError(f"Unexpected HTTP call: {method} {url}")

    monkeypatch.setattr(
        b4_local_auth._lib,
        "http_request",
        create_autospec(_lib.http_request, side_effect=_fake_http),
    )

    with pytest.raises(AssertionError) as share_exc:
        b4_local_auth._check_external_member_permissions(
            ctx,
            admin_uid="uid-admin",
            admin_ws_id="ws-admin",
            ext_token="ext-access-token-placeholder",
            ext_uid="uid-ext",
        )

    assert len(seeded_token_holder) == 1
    share_token = seeded_token_holder[0]
    # Failure assertion MUST NOT dump the full share response or the share token
    err_msg = str(share_exc.value)
    assert share_token not in err_msg
    assert "has_share_token=True" in err_msg
    assert "fields=" in err_msg

    # Share token MUST have been recorded in runtime-secrets immediately upon generation
    recorded_b4 = _lib.load_runtime_secrets(rt_file_b4)
    assert any(label == "LOCAL_SHARE_TOKEN" and val == share_token for label, val in recorded_b4)

    # Verify hitting LOCAL_SHARE_TOKEN in a log file blocks upload without leaking value
    artifacts_share = tmp_path / "artifacts-share"
    artifacts_share.mkdir()
    (artifacts_share / "check-output-local.txt").write_text(
        f"debug response leaked share_token={share_token}\n",
        encoding="utf-8",
    )
    rc_share_hit = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts_share),
            "--runtime-secrets-file",
            str(rt_file_b4),
            "--require-secrets",
        ]
    )
    assert rc_share_hit == 1
    share_out = capsys.readouterr()
    assert share_out.out == ""
    assert "check-output-local.txt: LOCAL_SHARE_TOKEN" in share_out.err
    assert share_token not in share_out.err


def test_ci_log_scanner_blocks_on_unreadable_file_oserror_and_shares_upload_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R3 Item 5:
    1. Any OSError reading an upload-eligible log file causes scan_ci_logs to return non-zero,
       report ONLY the filename (never OS error details/content), and refuse to emit the
       upload manifest.
    2. When clean, --manifest-out + --stage-dir produce the exact verified file list shared
       between scanning and uploading, and --file-list enforces the same fail-closed check."""
    env_file = tmp_path / ".env"
    secret_val = "scan_r3_secret_password_987654321"
    env_file.write_text(f"DB_PASSWORD={secret_val}\n", encoding="utf-8")

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    good_log = artifacts / "check-output-oss.txt"
    good_log.write_text("[b1] PASS\n", encoding="utf-8")
    unreadable_log = artifacts / "compose-logs-oss.txt"
    unreadable_log.write_text("clean content that fails to read\n", encoding="utf-8")
    excluded_dump = artifacts / "baseline-b1-oss.dump"
    excluded_dump.write_bytes(secret_val.encode("utf-8"))

    manifest_out = tmp_path / "upload-manifest.txt"
    stage_dir = tmp_path / "staged-artifacts"

    # 5a. Simulate OSError when reading compose-logs-oss.txt -> MUST fail non-zero, report
    #     ONLY the filename, and NOT write manifest_out.
    orig_read_bytes = Path.read_bytes

    def _failing_read_bytes(self: Path) -> bytes:
        if self.name == "compose-logs-oss.txt":
            raise PermissionError(f"sensitive_os_detail_{secret_val}")
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _failing_read_bytes)
    rc_unreadable = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts),
            "--env-file",
            str(env_file),
            "--exclude-glob",
            "*.dump",
            "--require-secrets",
            "--manifest-out",
            str(manifest_out),
            "--stage-dir",
            str(stage_dir),
        ]
    )
    assert rc_unreadable == 2
    unreadable_out = capsys.readouterr()
    assert unreadable_out.out == ""
    assert "  - compose-logs-oss.txt" in unreadable_out.err
    assert "sensitive_os_detail" not in unreadable_out.err
    assert secret_val not in unreadable_out.err
    assert not manifest_out.exists()

    # 5b. Restore readable Path.read_bytes -> scan passes, writes exact shared manifest & stage dir
    monkeypatch.setattr(Path, "read_bytes", orig_read_bytes)
    rc_ok = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts),
            "--env-file",
            str(env_file),
            "--exclude-glob",
            "*.dump",
            "--require-secrets",
            "--manifest-out",
            str(manifest_out),
            "--stage-dir",
            str(stage_dir),
        ]
    )
    assert rc_ok == 0
    capsys.readouterr()
    assert manifest_out.is_file()
    manifest_paths = [Path(p) for p in manifest_out.read_text(encoding="utf-8").splitlines() if p.strip()]
    assert sorted(p.name for p in manifest_paths) == ["check-output-oss.txt", "compose-logs-oss.txt"]
    assert all(p.parent == stage_dir.resolve() and p.is_file() for p in manifest_paths)

    # 5c. Shared --file-list also fails closed (filename only) if a listed file disappears / fails read
    missing_list = tmp_path / "shared-file-list.txt"
    missing_list.write_text(f"{good_log}\n{artifacts / 'vanished-log.txt'}\n", encoding="utf-8")
    rc_missing = scan_ci_logs.main(
        [
            "--file-list",
            str(missing_list),
            "--env-file",
            str(env_file),
            "--require-secrets",
            "--manifest-out",
            str(manifest_out),
        ]
    )
    assert rc_missing == 2
    err_missing = capsys.readouterr().err
    assert "  - vanished-log.txt" in err_missing
    assert not manifest_out.exists()


def test_ci_log_scanner_stages_only_inspected_files_excludes_skipped_types_and_blocks_corrupt_gzip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R4 Item 2:
    1. Only files that successfully completed content inspection enter --manifest-out / --stage-dir;
       skipped binary file types (.png, .webp, etc.) are explicitly excluded from the upload manifest.
    2. Corrupt gzip files (truncated or invalid deflate, .gz suffix or gzip magic header) fail
       closed by filename only and block upload (exit 2) without falling back to matching raw
       compressed bytes."""
    env_file = tmp_path / ".env"
    secret_val = "r4_gzip_and_skip_secret_123456789"
    env_file.write_text(f"DB_PASSWORD={secret_val}\n", encoding="utf-8")

    artifacts = tmp_path / "artifacts"
    (artifacts / "nested").mkdir(parents=True)
    clean_log = artifacts / "check-output-oss.txt"
    clean_log.write_text("[b1] PASS\n", encoding="utf-8")
    valid_gz = artifacts / "valid.log.gz"
    valid_gz.write_bytes(gzip.compress(b"clean gzipped log line\n"))
    # Skipped binary types (even if bytes contain secret text) must NEVER enter upload manifest
    skipped_png = artifacts / "screenshot.png"
    skipped_png.write_bytes(b"\x89PNG\r\n\x1a\n" + secret_val.encode("utf-8"))
    skipped_webp = artifacts / "nested" / "preview.webp"
    skipped_webp.write_bytes(b"RIFF....WEBP" + secret_val.encode("utf-8"))

    manifest_out = tmp_path / "upload-manifest.txt"
    stage_dir = tmp_path / "staged-artifacts"

    # 1. Clean logs + valid .gz + skipped binary types -> exit 0, ONLY inspected files staged/listed
    rc_ok = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts),
            "--env-file",
            str(env_file),
            "--require-secrets",
            "--manifest-out",
            str(manifest_out),
            "--stage-dir",
            str(stage_dir),
        ]
    )
    assert rc_ok == 0
    capsys.readouterr()
    assert manifest_out.is_file()
    manifest_paths = [
        Path(line) for line in manifest_out.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert sorted(p.name for p in manifest_paths) == ["check-output-oss.txt", "valid.log.gz"]
    staged_names = sorted(p.name for p in stage_dir.rglob("*") if p.is_file())
    assert staged_names == ["check-output-oss.txt", "valid.log.gz"]
    assert "screenshot.png" not in staged_names
    assert "preview.webp" not in staged_names

    # Direct API check: skipped_files explicitly records excluded binary types
    direct_res = scan_ci_logs.scan_paths_for_secrets(
        [artifacts],
        [("DB_PASSWORD", secret_val)],
        stage_dir=stage_dir,
    )
    assert direct_res.ok is True
    assert direct_res.files_scanned == 2
    assert direct_res.skipped_files == ("nested/preview.webp", "screenshot.png")
    assert sorted(p.name for p in direct_res.verified_files) == ["check-output-oss.txt", "valid.log.gz"]

    # Also verify skipped binary type explicitly listed in --file-list is excluded from upload manifest
    explicit_list = tmp_path / "explicit-list.txt"
    explicit_list.write_text(f"{clean_log}\n{skipped_png}\n", encoding="utf-8")
    rc_list = scan_ci_logs.main(
        [
            "--file-list",
            str(explicit_list),
            "--env-file",
            str(env_file),
            "--require-secrets",
            "--manifest-out",
            str(manifest_out),
            "--stage-dir",
            str(stage_dir),
        ]
    )
    assert rc_list == 0
    capsys.readouterr()
    list_manifest_paths = [
        Path(line) for line in manifest_out.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert [p.name for p in list_manifest_paths] == ["check-output-oss.txt"]

    # 2. Corrupt gzip files (truncated stream + invalid header + magic-bytes non-.gz) containing
    #    raw secret bytes -> MUST block upload by filename ONLY without falling back to raw-byte match!
    valid_bytes = gzip.compress(f"payload with {secret_val}\n".encode("utf-8"))
    truncated_gz = artifacts / "truncated.log.gz"
    truncated_gz.write_bytes(valid_bytes[: len(valid_bytes) // 2])
    bad_header_gz = artifacts / "corrupt-header.log.gz"
    bad_header_gz.write_bytes(f"not-real-gzip-{secret_val}".encode("utf-8"))
    magic_broken = artifacts / "nested" / "magic-broken.log"
    magic_broken.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03" + secret_val.encode("utf-8"))

    # Direct API check proves NO fallback matching of compressed bytes (hits == ())
    corrupt_res = scan_ci_logs.scan_paths_for_secrets(
        [artifacts],
        [("DB_PASSWORD", secret_val)],
        stage_dir=stage_dir,
    )
    assert corrupt_res.ok is False
    assert corrupt_res.hits == ()
    assert corrupt_res.read_errors == ()
    assert corrupt_res.decompress_errors == (
        "corrupt-header.log.gz",
        "nested/magic-broken.log",
        "truncated.log.gz",
    )
    assert corrupt_res.verified_files == ()
    assert not stage_dir.exists()

    # CLI check: exit 2, filename-only error, zero secret value leak, no manifest/stage written
    rc_corrupt = scan_ci_logs.main(
        [
            "--artifacts-dir",
            str(artifacts),
            "--env-file",
            str(env_file),
            "--require-secrets",
            "--manifest-out",
            str(manifest_out),
            "--stage-dir",
            str(stage_dir),
        ]
    )
    assert rc_corrupt == 2
    corrupt_out = capsys.readouterr()
    assert corrupt_out.out == ""
    assert "  - corrupt-header.log.gz" in corrupt_out.err
    assert "  - nested/magic-broken.log" in corrupt_out.err
    assert "  - truncated.log.gz" in corrupt_out.err
    assert secret_val not in corrupt_out.err
    assert not manifest_out.exists()
    assert not stage_dir.exists()


def test_ci_log_scanner_blocks_zero_byte_gzip_but_accepts_valid_empty_gzip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R4 review: a zero-byte .gz (no gzip header) blocks upload by filename;
    a valid gzip that decompresses to empty content still passes."""
    env_file = tmp_path / ".env"
    secret_val = "r4_zero_byte_gzip_secret_123456789"
    env_file.write_text(f"DB_PASSWORD={secret_val}\n", encoding="utf-8")

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "empty-content.log.gz").write_bytes(gzip.compress(b""))
    base_args = ["--env-file", str(env_file), "--require-secrets"]

    rc_ok = scan_ci_logs.main(["--artifacts-dir", str(artifacts), *base_args])
    assert rc_ok == 0
    capsys.readouterr()

    (artifacts / "truncated.log.gz").write_bytes(b"")
    manifest_out = tmp_path / "upload-manifest.txt"
    rc_bad = scan_ci_logs.main(
        ["--artifacts-dir", str(artifacts), *base_args, "--manifest-out", str(manifest_out)]
    )
    assert rc_bad == 2
    out = capsys.readouterr()
    assert "truncated.log.gz" in (out.out + out.err)
    assert secret_val not in (out.out + out.err)
