"""Lane 479: shadow-compare failure reason codes, undecodable formal snapshot, and the
already-paired older-than-floor duplicate conflict."""

from __future__ import annotations

import ast
import base64
import importlib.util
import io
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton"
RUNTIME_SCRIPTS_DIR = SCRIPTS_DIR / "research_runtime" / "scripts"
CLI_SCRIPT = SCRIPTS_DIR / "research_runtime" / "skills" / "market-digest" / "scripts" / "market_digest_cli.py"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _good_cov(pages: int = 1, listed: int = 1) -> dict[str, Any]:
    return {"pages": pages, "listed": listed, "more_unfetched": False, "failed_reads": 0}


_CFG = {
    "email_sources": {"domains": ["gs.com"], "priority_senders": []},
    "feishu_mail": {"user_folders": ["INBOX"]},
}


# ---------------------------------------------------------------------------
# 1. Reason codes: proxy -> client exception -> shift summary / report
# ---------------------------------------------------------------------------


def _user_bundle() -> dict[str, Any]:
    return {
        "mode": "user_only",
        "run_mode": "shadow",
        "ingest_backend": "shadow_compare_user_only",
        "production_source": "legacy_gws",
        "shadow_source": "user_only",
        "mail_exchange_handle": "handle-x",
        "user_mailbox": {
            "access_token": "user-at-SECRET",
            "expires_at": 1_700_007_200.0,
            "mailbox_id": "me",
            "auth_epoch": 1,
            "token_generation": 1,
        },
    }


@pytest.mark.parametrize(
    ("backend_reply", "expected"),
    [
        # FastAPI HTTPException puts the code under ``detail``; the message must not be forwarded.
        (
            (401, {"detail": {"code": "invalid_bridge_token", "message": "Missing or invalid token SECRET"}}),
            {"ok": False, "status": 401, "code": "invalid_bridge_token"},
        ),
        # Transport failure inside _default_http_json: code -1 + exception type name.
        (
            (0, {"code": -1, "error": "URLError"}),
            {"ok": False, "status": 502, "code": "epoch_check_failed", "detail": "URLError"},
        ),
        (
            (503, {"ok": False, "code": "feishu_app_not_configured", "message": "not configured"}),
            {"ok": False, "status": 503, "code": "feishu_app_not_configured"},
        ),
        # A code outside the protocol (e.g. raw upstream OAuth text) is never forwarded.
        (
            (403, {"ok": False, "code": "shorttokSECRET", "message": "x"}),
            {"ok": False, "status": 403, "code": "backend_error"},
        ),
        # A remote body shaped like a local transport failure is not read as one.
        (
            (502, {"code": -1, "error": "SECRETbody"}),
            {"ok": False, "status": 502, "code": "epoch_check_failed"},
        ),
    ],
)
def test_proxy_check_epoch_returns_backend_code_without_message(
    backend_reply: tuple[int, dict[str, Any]], expected: dict[str, Any]
) -> None:
    proxy_mod = _load_module("test_uds_proxy_l479", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")

    http_json = create_autospec(proxy_mod._default_http_json, return_value=backend_reply)
    proxy = proxy_mod.FeishuMailReadOnlyUdsProxy(
        _user_bundle(),
        backend_base_url="http://backend.local",
        admin_token="adm-tok",
        http_json_fn=http_json,
    )
    resp = proxy.handle_request({"session_secret": proxy._session_secret, "action": "check_epoch"})
    assert http_json.call_count == 1
    assert resp == expected
    assert "SECRET" not in json.dumps(resp)


def test_client_raises_proxy_call_error_with_safe_reason_code() -> None:
    fmi = _load_module("test_fmi_l479_client", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    client = fmi.FeishuMailProxyClient({"has_user_mailbox": True, "uds_socket_path": "/nonexistent"})
    replies = {
        "check_epoch": {"ok": False, "status": 502, "code": "token_refresh_failed", "detail": "URLError"},
        "list_messages": {"ok": False, "status": 403, "code": "mailbox_not_allowed", "detail": "Bearer SECRET"},
    }

    def _reply(*, action: str, mailbox: str = "", params: Any = None, timeout: float = 35.0) -> dict[str, Any]:
        _ = (mailbox, params, timeout)
        return replies[action]

    client.call = create_autospec(client.call, side_effect=_reply)
    with pytest.raises(fmi.ProxyCallError) as ei:
        client.check_epoch()
    assert isinstance(ei.value, RuntimeError)
    assert ei.value.reason_code == "token_refresh_failed"
    assert ei.value.reason_note == "status=502;detail=URLError"

    with pytest.raises(fmi.ProxyCallError) as ei2:
        client.list_messages("user")
    assert ei2.value.reason_code == "mailbox_not_allowed"
    # Unsafe free text is dropped, never persisted.
    assert ei2.value.reason_note == "status=403"
    assert "SECRET" not in str(ei2.value)


def _scan_proxy(fmi: Any, msg_ts: int) -> Any:
    eml = (
        b"From: analyst@gs.com\r\nSubject: OK\r\nMessage-ID: <rc-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nRC_BODY"
    )
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-l479"
    proxy._deadline_monotonic = None
    proxy.list_messages.return_value = {"items": ["fm-rc-1"], "has_more": False, "page_token": ""}
    proxy.get_message.return_value = {
        "message_id": "fm-rc-1",
        "internal_date": str(msg_ts),
        "raw": base64.urlsafe_b64encode(eml).decode("ascii"),
    }
    return proxy


def _prod_items(fmi: Any, msg_ts: int) -> list[dict[str, Any]]:
    return [
        {
            "id": "g-rc-1",
            "source_type": "sales-notes",
            "rfc_message_id": "rc-1@gs.com",
            "body_sha256": fmi.canonical_body_sha256("RC_BODY"),
            "image_count": 0,
            "internal_date_ms": msg_ts,
        }
    ]


def test_epoch_check_and_scan_failures_record_reason_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fmi = _load_module("test_fmi_l479_shadow", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l479_shadow", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.delenv("MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS", raising=False)
    msg_ts = int(datetime(2026, 12, 4, 7, 0, tzinfo=UTC).timestamp() * 1000)

    # Epoch check fails after a clean scan.
    proxy = _scan_proxy(fmi, msg_ts)
    proxy.check_epoch.side_effect = fmi.ProxyCallError("token_refresh_failed", status=502, detail="URLError")
    summary = cli._finalize_shadow_compare_after_gmail(
        fmi=fmi,
        proxy=proxy,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        shadow_failure_reason=None,
        config=_CFG,
        date_str="2026-12-04",
        period="PM",
        prod_compare_items=_prod_items(fmi, msg_ts),
        prod_coverage=_good_cov(),
        execution_id="exec-l479-epoch",
    )
    expected = "shadow_epoch_check_failed:ProxyCallError:token_refresh_failed(status=502;detail=URLError)"
    assert summary["all_green"] is False
    assert summary["shadow_error"] == expected
    assert expected in summary["all_green_reasons"]
    rep_path = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / "shadow_2026-12-04_PM_exec-l479-epoch.json"
    rep = json.loads(rep_path.read_text(encoding="utf-8"))
    assert rep["shadow_error"] == expected
    assert expected in rep["all_green_reasons"]

    # Scan fails on the proxy reply.
    proxy2 = _scan_proxy(fmi, msg_ts)
    proxy2.list_messages.side_effect = fmi.ProxyCallError("mailbox_not_allowed", action="list_messages", status=403)
    summary2 = cli._finalize_shadow_compare_after_gmail(
        fmi=fmi,
        proxy=proxy2,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        shadow_failure_reason=None,
        config=_CFG,
        date_str="2026-12-04",
        period="AM",
        prod_compare_items=_prod_items(fmi, msg_ts),
        prod_coverage=_good_cov(),
        execution_id="exec-l479-scan",
    )
    assert summary2["shadow_error"] == "shadow_scan_failed:ProxyCallError:mailbox_not_allowed(status=403)"

    # Exceptions without a reason code keep the old format.
    assert cli._shadow_failure_reason("shadow_scan_failed", RuntimeError("x")) == "shadow_scan_failed:RuntimeError"

    # The host copies reasons into shift state and the verdict file truncated at 200 chars.
    vpath = fmi.write_shadow_execution_verdict(
        tmp_path,
        execution_id="exec-l479-epoch",
        verdict="failed",
        ok=False,
        all_green=False,
        report_written=True,
        reason=summary["shadow_error"],
        all_green_reasons=summary["all_green_reasons"],
    )
    vdoc = json.loads(Path(vpath).read_text(encoding="utf-8"))
    assert vdoc["reason"] == expected
    assert expected in vdoc["all_green_reasons"]


# ---------------------------------------------------------------------------
# 2. #11: undecodable formal snapshot is kept and fails the shift
# ---------------------------------------------------------------------------


def _setup_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Any:
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        monkeypatch.syspath_prepend(str(RUNTIME_SCRIPTS_DIR))
    cli = _load_module(name, CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "WORKSPACE", tmp_path)
    monkeypatch.setattr(cli, "DB_PATH", tmp_path / "skills" / "market-digest" / "vectors.db")
    monkeypatch.setattr(cli, "DIGEST_OUTPUT_DIR", tmp_path / "skills" / "market-digest" / "output")
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    return cli


@pytest.mark.parametrize("raw", [b'{"emails": [{"id": "a\xff\xfe"}]}', b'{"emails": [ truncated'])
def test_undecodable_formal_snapshot_is_kept_and_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_corrupt_{len(raw)}")
    vec_conn = cli.init_feishu_db()
    try:
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_bytes(raw)
        with pytest.raises(cli.CorruptFormalSnapshotError) as ei:
            cli._load_committed_prior_snapshot(out_file, vec_conn, expected_date="2026-12-04", expected_period="AM")
        assert ei.value.code == "formal_snapshot_undecodable"
        assert out_file.read_bytes() == raw
    finally:
        vec_conn.close()


def test_undecodable_formal_snapshot_falls_back_to_committed_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_backup")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        fmi.record_batch_commit(
            vec_conn,
            batch_id="batch_l479",
            ingest_backend="feishu_mail",
            bound_provider_account_id="ou_acct_1",
            bound_auth_epoch=1,
            date_str="2026-12-04",
            period="AM",
            commit=True,
        )
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_bytes(b'{"emails": [{"id": "a\xff"}]}')
        backup = cli._committed_snapshot_backup_path(out_file)
        backup.write_text(
            json.dumps(
                {
                    "date": "2026-12-04",
                    "period": "AM",
                    "raw_chunks_indexed": 2,
                    "emails": [{"id": "feishu:user:kept-1", "subject": "Kept"}],
                    "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": "batch_l479"},
                }
            ),
            encoding="utf-8",
        )
        emails, chunks, reason = cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert [e["id"] for e in emails] == ["feishu:user:kept-1"]
        assert chunks == 2
        assert reason is None
        # The backup became the formal snapshot again, so a no-new-mail shift hands the host
        # a readable file.
        restored = json.loads(out_file.read_text(encoding="utf-8"))
        assert [e["id"] for e in restored["emails"]] == ["feishu:user:kept-1"]
    finally:
        vec_conn.close()


def _commit(fmi: Any, vec_conn: Any, batch_id: str, date_str: str = "2026-12-04", period: str = "AM") -> None:
    fmi.record_batch_commit(
        vec_conn,
        batch_id=batch_id,
        ingest_backend="feishu_mail",
        date_str=date_str,
        period=period,
        commit=True,
    )


def _snapshot(batch_id: str, ids: list[str], date_str: str = "2026-12-04", period: str = "AM") -> str:
    return json.dumps(
        {
            "ok": True,
            "status": "emails_fetched",
            "date": date_str,
            "period": period,
            "emails": [{"id": i, "from": "a@gs.com", "body": i} for i in ids],
            "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": batch_id},
        }
    )


def _host_config(mdi: Any, cli: Any, tmp_path: Path) -> Any:
    return mdi.PrepareConfig(
        state_root=tmp_path / "st",
        skill_dir=tmp_path / "skills" / "market-digest",
        tmtb_script=tmp_path / "tmtb.py",
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )


@pytest.mark.parametrize("side", ["cli", "host"])
def test_undecodable_formal_without_backup_blocks_candidate_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_cand_nobk_{side}")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_cand")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_text('{"emails": [ truncated', encoding="utf-8")
        cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_cand.1.tmp"
        cand.write_text(_snapshot("b_cand", ["cand-1"]), encoding="utf-8")
        # A healthy sibling slot with its own committed candidate is still recovered.
        _commit(fmi, vec_conn, "b_pm", period="PM")
        pm_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_PM.json.candidate.b_pm.2.tmp"
        pm_cand.write_text(_snapshot("b_pm", ["pm-1"], period="PM"), encoding="utf-8")

        if side == "cli":
            cli._recover_committed_candidate_snapshots(cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_PM.json", vec_conn)
            pm_doc = json.loads((cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_PM.json").read_text(encoding="utf-8"))
            assert [e["id"] for e in pm_doc["emails"]] == ["pm-1"]
            with pytest.raises(cli.CorruptFormalSnapshotError):
                cli._load_committed_prior_snapshot(out_file, vec_conn, expected_date="2026-12-04", expected_period="AM")
        else:
            mdi = _load_module("test_mdi_l479_cand_nobk", SCRIPTS_DIR / "market_digest_inputs.py")
            assert mdi._recover_committed_candidate_for_date(_host_config(mdi, cli, tmp_path), "2026-12-04", "AM") is False
        assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'
        assert cand.exists()
    finally:
        vec_conn.close()


@pytest.mark.parametrize("side", ["cli", "host"])
def test_undecodable_formal_with_backup_acts_as_formal_for_candidate_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_cand_bk_{side}")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_v1")
        _commit(fmi, vec_conn, "b_v2")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_bytes(b'{"emails": [{"id": "a\xff"}]}')
        cli._committed_snapshot_backup_path(out_file).write_text(_snapshot("b_v1", ["kept-1"]), encoding="utf-8")
        cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_v2.1.tmp"
        cand.write_text(_snapshot("b_v2", ["new-2"]), encoding="utf-8")

        if side == "cli":
            assert cli._recover_committed_candidate_snapshots(out_file, vec_conn) is True
        else:
            mdi = _load_module("test_mdi_l479_cand_bk", SCRIPTS_DIR / "market_digest_inputs.py")
            assert mdi._recover_committed_candidate_for_date(_host_config(mdi, cli, tmp_path), "2026-12-04", "AM") is True
        doc = json.loads(out_file.read_text(encoding="utf-8"))
        assert sorted(e["id"] for e in doc["emails"]) == ["kept-1", "new-2"]
        assert doc["mail_commit"]["batch_id"] == "b_v2"
    finally:
        vec_conn.close()


def test_gmail_formal_entry_refuses_undecodable_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_gmail")
    monkeypatch.setattr(cli, "JSON_MODE", True)
    fetch = create_autospec(cli.fetch_new_emails, return_value=[])
    monkeypatch.setattr(cli, "fetch_new_emails", fetch)
    date_str = datetime.now(cli.timezone(cli.timedelta(hours=8))).strftime("%Y-%m-%d")
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{date_str}_AM.json"
    out_file.write_text('{"emails": [ truncated', encoding="utf-8")

    with pytest.raises(SystemExit) as ei:
        cli._run_gmail_formal_digest_and_output("AM", {"email_sources": {"domains": ["gs.com"]}})
    assert ei.value.code == 1
    assert json.loads(capsys.readouterr().out)["code"] == "formal_snapshot_undecodable"
    assert fetch.call_count == 0
    assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'


def test_utf8_corrupt_formal_with_backup_commits_new_mail_on_top_of_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_commit")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_v1")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        corrupt = b'{"emails": [{"id": "a\xff"}]}'
        out_file.write_bytes(corrupt)
        backup = cli._committed_snapshot_backup_path(out_file)
        backup.write_text(_snapshot("b_v1", ["kept-1"]), encoding="utf-8")

        # Backing up an undecodable snapshot is a no-op, never a crash or a bad backup.
        cli._preserve_committed_snapshot_backup(out_file, vec_conn)
        assert out_file.read_bytes() == corrupt
        assert json.loads(backup.read_text(encoding="utf-8"))["emails"][0]["id"] == "kept-1"

        prior_emails, prior_chunks, _reason = cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        body_text = "L479 new research body"
        dkey, norm_rfc, body_sha = fmi.compute_mail_dedupe_key("l479-new@gs.com", body_text)
        mail_obj = {
            "id": "feishu:user:fm-new",
            "from": "analyst@gs.com",
            "subject": "New Note",
            "date": "2026-12-04",
            "body": body_text,
            "rfc_message_id": norm_rfc,
            "dedupe_key": dkey,
            "body_sha256": body_sha,
            "source": "sales-notes",
            "is_priority": False,
            "research_eligible": True,
            "internal_date_ms": 1764800000000,
            "_mime_payload": {},
            "_feishu_attachments": [],
        }
        prod_res = {
            "emails": [dict(mail_obj)],
            "staged_items": [
                {
                    "mailbox_key": "user",
                    "feishu_message_id": "fm-new",
                    "source_type": "sales-notes",
                    "mail": dict(mail_obj),
                    "staged_payload_path": None,
                    "summary": cli._build_email_summary_entry(mail_obj),
                    "internal_date_ms": mail_obj["internal_date_ms"],
                }
            ],
            "prior_emails": prior_emails,
            "prior_chunks": prior_chunks,
            "coverage": _good_cov(),
        }
        proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        proxy.ingest_backend = "feishu_user_only"
        proxy.mode = "user_only"
        proxy.run_mode = "production"
        proxy.check_epoch.return_value = None
        monkeypatch.setattr(cli, "embed_texts", create_autospec(cli.embed_texts, return_value=[[0.1, 0.2]]))
        monkeypatch.setattr(
            cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)
        )
        cli._commit_feishu_production_batch(
            prod_res,
            proxy=proxy,
            config={"email_sources": {"domains": ["gs.com"], "priority_senders": []}, "embedding": {"model": "stub"}},
            date_str="2026-12-04",
            period="AM",
            out_file=out_file,
            vec_conn=vec_conn,
        )
        doc = json.loads(out_file.read_text(encoding="utf-8"))
        assert sorted(e["id"] for e in doc["emails"]) == ["feishu:user:fm-new", "kept-1"]
    finally:
        vec_conn.close()


def test_feishu_production_entry_refuses_undecodable_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """L708: the Feishu production digest keeps an undecodable formal snapshot and fails the shift."""
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l487_feishu_corrupt")
    monkeypatch.setattr(cli, "JSON_MODE", True)
    fmi = cli.feishu_ingest_helpers()
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.production_source = "feishu_user_only"
    proxy.shadow_source = None
    proxy.ingest_backend = "feishu_user_only"
    proxy.execution_id = "exec-l487-corrupt"
    monkeypatch.setattr(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=proxy))
    desc = {
        "uds_socket_path": "/tmp/fake-l487.sock",
        "ingest_backend": "feishu_user_only",
        "mode": "user_only",
        "run_mode": "production",
        "production_source": "feishu_user_only",
        "shadow_source": None,
        "has_user_mailbox": True,
        "has_public_mailbox": False,
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(desc) + "\n"))
    date_str = datetime.now(cli.timezone(cli.timedelta(hours=8))).strftime("%Y-%m-%d")
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{date_str}_AM.json"
    out_file.write_text('{"emails": [ truncated', encoding="utf-8")

    with pytest.raises(SystemExit) as ei:
        cli.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=True), {"email_sources": {"domains": ["gs.com"]}})
    assert ei.value.code == 1
    assert json.loads(capsys.readouterr().out)["code"] == "formal_snapshot_undecodable"
    assert proxy.list_messages.call_count == 0
    assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'


# ---------------------------------------------------------------------------
# 3. #16: already-paired older-than-floor message with a differing second copy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("second_from", ["analyst@gs.com", "someone@outside-filter.example"])
def test_older_than_floor_paired_message_with_differing_copy_records_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_from: str
) -> None:
    fmi = _load_module(f"test_fmi_l479_floor_{len(second_from)}", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module(f"test_cli_l479_floor_{len(second_from)}", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)

    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    old_ms = now_ms - 6 * 3600 * 1000
    floor = create_autospec(cli._compute_shadow_initial_window_ms, return_value=now_ms - 3600 * 1000)
    monkeypatch.setattr(cli, "_compute_shadow_initial_window_ms", floor)

    eml_1 = (
        b"From: analyst@gs.com\r\nSubject: Note\r\nMessage-ID: <old1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nOLD_V1"
    )
    eml_2 = (
        f"From: {second_from}\r\nSubject: Note\r\nMessage-ID: <old1@gs.com>\r\n".encode()
        + b"Content-Type: text/plain; charset=utf-8\r\n\r\nOLD_V2_DIFFERENT"
    )
    calls = {"n": 0}

    def _get_msg(mb: str, mid: str) -> dict[str, Any]:
        _ = mb
        calls["n"] += 1
        raw = eml_1 if calls["n"] == 1 else eml_2
        return {"message_id": mid, "internal_date": str(old_ms), "raw": base64.urlsafe_b64encode(raw).decode("ascii")}

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-l479-floor"
    proxy.list_messages.return_value = {"items": ["fm-old"], "has_more": False, "page_token": ""}
    proxy.get_message.side_effect = _get_msg

    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config={**_CFG, "feishu_mail": {"user_folders": ["INBOX", "ARCHIVE"]}},
        date_str="2026-12-04",
        period="AM",
        prod_compare_items=[
            {
                "id": "g-old",
                "source_type": "sales-notes",
                "rfc_message_id": "old1@gs.com",
                "body_sha256": fmi.canonical_body_sha256("OLD_V1"),
                "image_count": 0,
            }
        ],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(),
        write_report=False,
        execution_id="exec-l479-floor",
    )
    assert calls["n"] == 2
    assert summary["all_green"] is False
    assert "shadow_duplicate_message_conflict" in summary["all_green_reasons"]


# ---------------------------------------------------------------------------
# Round 3: one reason-code list, shared backup check, Gmail entry restore, other-slot isolation
# ---------------------------------------------------------------------------


def _str_constants(node: ast.AST) -> set[str]:
    """String literals a code expression can evaluate to (``"x"``, ``a or "x"``, ``str(...)``)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.BoolOp):
        return set().union(*(_str_constants(v) for v in node.values))
    if isinstance(node, ast.IfExp):
        return _str_constants(node.body) | _str_constants(node.orelse)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str" and node.args:
        return _str_constants(node.args[0])
    return set()


def _backend_reason_codes() -> set[str]:
    codes: set[str] = set()
    mail = ast.parse((REPO_ROOT / "src/dalton/integrations/market_digest_mail.py").read_text(encoding="utf-8"))
    for node in ast.walk(mail):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "MailExchangeError" and node.args:
            codes |= _str_constants(node.args[0])
    router = ast.parse((REPO_ROOT / "src/dalton/app/market_digest_mail_router.py").read_text(encoding="utf-8"))
    for node in ast.walk(router):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if isinstance(k, ast.Constant) and k.value == "code":
                    codes |= _str_constants(v)
    execution = ast.parse((REPO_ROOT / "src/dalton/database/market_digest.py").read_text(encoding="utf-8"))
    for node in ast.walk(execution):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_MESSAGES" for t in node.targets):
            assert isinstance(node.value, ast.Dict)
            codes |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
    oauth = ast.parse((REPO_ROOT / "src/dalton/services/user_integrations_oauth.py").read_text(encoding="utf-8"))
    classes = {n.name: n for n in oauth.body if isinstance(n, ast.ClassDef)}

    def _is_personal(cls: ast.ClassDef) -> bool:
        if cls.name == "PersonalIntegrationError":
            return True
        return any(isinstance(b, ast.Name) and b.id in classes and _is_personal(classes[b.id]) for b in cls.bases)

    for cls in classes.values():
        if _is_personal(cls):
            for st in cls.body:
                if isinstance(st, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "code" for t in st.targets):
                    codes |= _str_constants(st.value)
    # ``code=`` passed at the raise site, as a literal or through a local name (``code=err_code``).
    assigned: dict[str, list[ast.expr]] = {}
    for node in ast.walk(oauth):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    assigned.setdefault(t.id, []).append(node.value)
    for node in ast.walk(oauth):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "code":
                    codes |= _str_constants(kw.value)
                    if isinstance(kw.value, ast.Name):
                        for value in assigned.get(kw.value.id, []):
                            codes |= _str_constants(value)
    return codes


def test_reason_code_list_is_shared_and_covers_backend_codes() -> None:
    codes_mod = _load_module("test_codes_l479", RUNTIME_SCRIPTS_DIR / "feishu_mail_proxy_codes.py")
    proxy_mod = _load_module("test_uds_proxy_l479_codes", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    import research_image_ingest

    allowed = codes_mod.FEISHU_MAIL_PROXY_REASON_CODES
    for check in (proxy_mod._is_proxy_reason_code, research_image_ingest.is_proxy_reason_code):
        assert Path(check.__code__.co_filename).resolve() == Path(codes_mod.is_proxy_reason_code.__code__.co_filename).resolve()
    backend = _backend_reason_codes()
    assert {"execution_not_running", "invalid_bridge_token", "unexpected_write_scopes", "refresh_ambiguous_expired"} <= backend
    missing = sorted(backend - allowed)
    assert not missing, f"add these backend reason codes to feishu_mail_proxy_codes.py: {missing}"


def test_reason_codes_cover_oauth_upstream_error_codes() -> None:
    """The backend passes ``code=upstream_err.error_code``; every ``error_code=`` in the OAuth client must survive."""
    codes_mod = _load_module("test_codes_l479_oauth", RUNTIME_SCRIPTS_DIR / "feishu_mail_proxy_codes.py")
    tree = ast.parse((REPO_ROOT / "src/dalton/integrations/oauth_clients.py").read_text(encoding="utf-8"))
    literals: set[str] = set()
    prefixes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg != "error_code":
                    continue
                for sub in ast.walk(kw.value):
                    if isinstance(sub, ast.JoinedStr) and sub.values and isinstance(sub.values[0], ast.Constant):
                        prefixes.add(sub.values[0].value)
                literals |= _str_constants(kw.value)
    assert {"malformed_response", "missing_access_token"} <= literals and {"feishu_", "http_"} <= prefixes
    rejected = sorted(c for c in literals | {p + "503" for p in prefixes} if not codes_mod.is_proxy_reason_code(c))
    assert not rejected, f"add these OAuth error codes to feishu_mail_proxy_codes.py: {rejected}"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("feishu_20024", "feishu_20024"),
        ("http_503", "http_503"),
        ("unexpected_write_scopes", "unexpected_write_scopes"),
        ("feishu_x", "backend_error"),
        ("http_5030", "backend_error"),
    ],
)
def test_proxy_keeps_feishu_error_number_and_refresh_codes(code: str, expected: str) -> None:
    proxy_mod = _load_module(f"test_uds_proxy_l479_fs_{code}", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    assert proxy_mod._backend_failure(401, {"detail": {"code": code, "message": "m"}}, "token_unavailable") == {
        "ok": False,
        "status": 401,
        "code": expected,
    }


def test_proxy_forwards_execution_check_code() -> None:
    proxy_mod = _load_module("test_uds_proxy_l479_exec", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    http_json = create_autospec(
        proxy_mod._default_http_json, return_value=(403, {"ok": False, "code": "execution_not_running", "message": "m"})
    )
    proxy = proxy_mod.FeishuMailReadOnlyUdsProxy(
        _user_bundle(), backend_base_url="http://backend.local", admin_token="adm-tok", http_json_fn=http_json
    )
    resp = proxy.handle_request({"session_secret": proxy._session_secret, "action": "check_epoch"})
    assert resp == {"ok": False, "status": 403, "code": "execution_not_running"}


@pytest.mark.parametrize("side", ["cli", "host"])
@pytest.mark.parametrize("backup", ["{}", _snapshot("b_v1", ["kept-1"], date_str="2026-12-03")])
def test_backup_without_matching_date_period_and_emails_is_not_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str, backup: str
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_badbk_{side}_{len(backup)}")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_v1")
        _commit(fmi, vec_conn, "b_v2")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        out_file.write_text('{"emails": [ truncated', encoding="utf-8")
        cli._committed_snapshot_backup_path(out_file).write_text(backup, encoding="utf-8")
        cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_v2.1.tmp"
        cand.write_text(_snapshot("b_v2", ["new-2"]), encoding="utf-8")
        if side == "cli":
            with pytest.raises(cli.CorruptFormalSnapshotError):
                cli._load_committed_prior_snapshot(out_file, vec_conn, expected_date="2026-12-04", expected_period="AM")
        else:
            mdi = _load_module(f"test_mdi_l479_badbk_{len(backup)}", SCRIPTS_DIR / "market_digest_inputs.py")
            assert mdi._recover_committed_candidate_for_date(_host_config(mdi, cli, tmp_path), "2026-12-04", "AM") is False
        assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'
        assert cand.exists()
    finally:
        vec_conn.close()


@pytest.mark.parametrize("feishu_backup", [False, True])
def test_gmail_formal_entry_restores_undecodable_snapshot_from_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], feishu_backup: bool
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_gmail_bk_{feishu_backup}")
    monkeypatch.setattr(cli, "JSON_MODE", True)
    monkeypatch.setattr(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, return_value=[]))
    monkeypatch.setattr(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={}))
    monkeypatch.setattr(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={}))
    date_str = datetime.now(cli.timezone(cli.timedelta(hours=8))).strftime("%Y-%m-%d")
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{date_str}_AM.json"
    out_file.write_text('{"emails": [ truncated', encoding="utf-8")
    if feishu_backup:
        vec_conn = cli.init_feishu_db()
        _commit(cli.feishu_ingest_helpers(), vec_conn, "b_gm", date_str=date_str)
        vec_conn.close()
        backup = _snapshot("b_gm", ["kept-gm"], date_str=date_str)
    else:
        backup = json.dumps({"date": date_str, "period": "AM", "emails": [{"id": "kept-gm"}]})
    cli._committed_snapshot_backup_path(out_file).write_text(backup, encoding="utf-8")

    cli._run_gmail_formal_digest_and_output("AM", {"email_sources": {"domains": ["gs.com"]}})
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert [e["id"] for e in json.loads(out_file.read_text(encoding="utf-8"))["emails"]] == ["kept-gm"]


def _fail_backup_write(cli: Any, monkeypatch: pytest.MonkeyPatch, backup_path: Path) -> None:
    """Make writing ``backup_path`` raise ``PermissionError``; other writes go through."""
    helpers = cli.image_helpers()
    real_atomic = helpers.atomic_json

    def _atomic(path: Any, data: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path) == backup_path:
            raise PermissionError("read-only")
        return real_atomic(path, data, *args, **kwargs)

    monkeypatch.setattr(helpers, "atomic_json", create_autospec(real_atomic, side_effect=_atomic))


@pytest.mark.parametrize("fail_at", ["restore", "backup"])
def test_other_slot_restore_failure_or_uncommitted_candidate_does_not_stop_current_shift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fail_at: str
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_other_slot_{fail_at}")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_old", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_old2", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_cur")
        # Previous slot: undecodable, valid backup, committed candidate; restoring it fails.
        old = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-03_PM.json"
        old.write_text('{"emails": [ truncated', encoding="utf-8")
        cli._committed_snapshot_backup_path(old).write_text(
            _snapshot("b_old", ["old-1"], date_str="2026-12-03", period="PM"), encoding="utf-8"
        )
        old_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-03_PM.json.candidate.b_old2.1.tmp"
        old_cand.write_text(_snapshot("b_old2", ["old-2"], date_str="2026-12-03", period="PM"), encoding="utf-8")
        # Earlier slot: undecodable, valid backup, only an uncommitted candidate -> left alone.
        older = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-03_AM.json"
        older.write_text('{"emails": [ truncated', encoding="utf-8")
        _commit(fmi, vec_conn, "b_older", date_str="2026-12-03")
        cli._committed_snapshot_backup_path(older).write_text(
            _snapshot("b_older", ["older-1"], date_str="2026-12-03"), encoding="utf-8"
        )
        (cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-03_AM.json.candidate.b_never.1.tmp").write_text(
            _snapshot("b_never", ["x"], date_str="2026-12-03"), encoding="utf-8"
        )
        cur = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        cur.write_text(_snapshot("b_cur", ["cur-1"]), encoding="utf-8")

        if fail_at == "restore":
            real_restore = cli._restore_undecodable_formal_from_backup

            def _fail_restore(out_file: Path, conn: Any) -> Any:
                if out_file == old:
                    raise PermissionError("read-only")
                return real_restore(out_file, conn)

            monkeypatch.setattr(
                cli, "_restore_undecodable_formal_from_backup", create_autospec(real_restore, side_effect=_fail_restore)
            )
        else:
            _fail_backup_write(cli, monkeypatch, cli._committed_snapshot_backup_path(old))
        emails, _chunks, reason = cli._load_committed_prior_snapshot(
            cur, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert [e["id"] for e in emails] == ["cur-1"] and reason is None
        assert old_cand.exists()
        old_text = old.read_text(encoding="utf-8")
        if fail_at == "restore":
            assert old_text == '{"emails": [ truncated'
        else:
            # Restored and promoted; only the backup written after the promotion failed.
            assert sorted(e["id"] for e in json.loads(old_text)["emails"]) == ["old-1", "old-2"]
        assert older.read_text(encoding="utf-8") == '{"emails": [ truncated'
        assert f"WARNING: could not restore, promote or back up {old.name}" in capsys.readouterr().err
    finally:
        vec_conn.close()


# ---------------------------------------------------------------------------
# Round 4: CLI backup fallback uses the shared check; host writes back only for a committed candidate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "backup",
    [
        "{}",
        _snapshot("b_v1", ["kept-1"], period="PM"),
        _snapshot("b_v1", ["kept-1"], date_str="2026-12-03"),
        json.dumps({"date": "2026-12-04", "period": "AM", "emails": [{"id": "x"}], "mail_commit": "b_v1"}),
        json.dumps({"date": "2026-12-04", "period": "AM", "emails": [{"id": "x"}], "mail_commit": None}),
    ],
)
def test_cli_backup_fallback_skips_unusable_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backup: str) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l479_fallback_{tmp_path.name}")
    vec_conn = cli.init_feishu_db()
    try:
        _commit(cli.feishu_ingest_helpers(), vec_conn, "b_v1")
        out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        cli._committed_snapshot_backup_path(out_file).write_text(backup, encoding="utf-8")
        emails, chunks, _reason = cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert emails == [] and chunks == 0
        # The matching committed backup is still used.
        cli._committed_snapshot_backup_path(out_file).write_text(_snapshot("b_v1", ["kept-1"]), encoding="utf-8")
        emails, _chunks, reason = cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert [e["id"] for e in emails] == ["kept-1"] and reason is None
    finally:
        vec_conn.close()


def test_host_does_not_restore_next_day_backup_without_committed_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_host_nocand")
    vec_conn = cli.init_feishu_db()
    try:
        _commit(cli.feishu_ingest_helpers(), vec_conn, "b_v1")
    finally:
        vec_conn.close()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
    out_file.write_text('{"emails": [ truncated', encoding="utf-8")
    cli._committed_snapshot_backup_path(out_file).write_text(_snapshot("b_v1", ["old-1"]), encoding="utf-8")
    (cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-04_AM.json.candidate.b_never.1.tmp").write_text(
        _snapshot("b_never", ["x"]), encoding="utf-8"
    )
    mdi = _load_module("test_mdi_l479_host_nocand", SCRIPTS_DIR / "market_digest_inputs.py")
    attempt = {
        "period": "AM",
        "started_hkt_date": "2026-12-03",
        "started_unix": datetime.now(UTC).timestamp() - 1,
        "may_cross_midnight": True,
        "mail_production_source": "feishu_user_only",
    }
    doc, _raw, kind, _err = mdi._select_digest(_host_config(mdi, cli, tmp_path), attempt, None)
    assert doc is None and kind == "error"
    assert out_file.read_text(encoding="utf-8") == '{"emails": [ truncated'


def test_unusable_formal_never_replaces_valid_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_empty_formal")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_old", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_new", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_cur")
        old = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-03_PM.json"
        old.write_text("{}", encoding="utf-8")
        backup = _snapshot("b_old", ["old-1"], date_str="2026-12-03", period="PM")
        cli._committed_snapshot_backup_path(old).write_text(backup, encoding="utf-8")
        (cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-03_PM.json.candidate.b_new.1.tmp").write_text(
            _snapshot("b_new", ["new-1"], date_str="2026-12-03", period="PM"), encoding="utf-8"
        )
        cur = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        cur.write_text(_snapshot("b_cur", ["cur-1"]), encoding="utf-8")
        cli._load_committed_prior_snapshot(cur, vec_conn, expected_date="2026-12-04", expected_period="AM")
        assert cli._committed_snapshot_backup_path(old).read_text(encoding="utf-8") == backup
        cli._preserve_committed_snapshot_backup(old, vec_conn)
        assert cli._committed_snapshot_backup_path(old).read_text(encoding="utf-8") == backup
    finally:
        vec_conn.close()


def test_backup_write_failure_after_promotion_warns_and_skips_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l479_backup_warn")
    fmi = cli.feishu_ingest_helpers()
    vec_conn = cli.init_feishu_db()
    try:
        _commit(fmi, vec_conn, "b_old", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_new", date_str="2026-12-03", period="PM")
        _commit(fmi, vec_conn, "b_cur")
        old = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-03_PM.json"
        old.write_text(_snapshot("b_old", ["old-1"], date_str="2026-12-03", period="PM"), encoding="utf-8")
        (cli.DIGEST_OUTPUT_DIR / ".digest_2026-12-03_PM.json.candidate.b_new.1.tmp").write_text(
            _snapshot("b_new", ["new-1"], date_str="2026-12-03", period="PM"), encoding="utf-8"
        )
        cur = cli.DIGEST_OUTPUT_DIR / "digest_2026-12-04_AM.json"
        cur.write_text(_snapshot("b_cur", ["cur-1"]), encoding="utf-8")
        _fail_backup_write(cli, monkeypatch, cli._committed_snapshot_backup_path(old))
        emails, _chunks, reason = cli._load_committed_prior_snapshot(
            cur, vec_conn, expected_date="2026-12-04", expected_period="AM"
        )
        assert [e["id"] for e in emails] == ["cur-1"] and reason is None
        assert f"WARNING: could not restore, promote or back up {old.name}" in capsys.readouterr().err
    finally:
        vec_conn.close()


# ---------------------------------------------------------------------------
# Lane 487: back on Gmail, mail a Feishu run already ingested is only labelled
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("with_table", [True, False])
def test_gmail_path_only_labels_mail_already_ingested_from_feishu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], with_table: bool
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l487_gmail_dedupe_{with_table}")
    monkeypatch.setattr(cli, "JSON_MODE", True)
    fmi = cli.feishu_ingest_helpers()
    if with_table:
        vec_conn = cli.init_feishu_db()
        try:
            date_str = datetime.now(cli.timezone(cli.timedelta(hours=8))).strftime("%Y-%m-%d")
            _commit(fmi, vec_conn, "b_fs", date_str=date_str)
            fmi.mark_batch_snapshot_published(vec_conn, "b_fs", commit=True)
            dkey, norm_rfc, body_sha = fmi.compute_mail_dedupe_key("<seen@gs.com>", "SEEN")
            fmi.record_ingested_dedupe(
                vec_conn,
                dedupe_key=dkey,
                gmail_email_id=None,
                rfc_message_id=norm_rfc,
                body_sha256=body_sha,
                source_channel="feishu_user",
                source_msg_id="fs-1",
                batch_id="b_fs",
            )
        finally:
            vec_conn.close()

    def _mail(mid: str, rfc: str, body: str) -> dict[str, Any]:
        return {
            "id": mid,
            "from": "analyst@gs.com",
            "subject": "Note",
            "date": "2026-12-10",
            "body": body,
            "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": rfc}]}},
        }

    monkeypatch.setattr(
        cli,
        "fetch_new_emails",
        create_autospec(cli.fetch_new_emails, return_value=[_mail("g-seen", "<seen@gs.com>", "SEEN"), _mail("g-new", "<new@gs.com>", "NEW")]),
    )
    index = create_autospec(cli.index_raw_emails, return_value=1)
    label = create_autospec(cli.label_emails, return_value=None)
    monkeypatch.setattr(cli, "index_raw_emails", index)
    monkeypatch.setattr(cli, "label_emails", label)
    monkeypatch.setattr(cli, "queue_email_images", create_autospec(cli.queue_email_images, return_value=None))
    monkeypatch.setattr(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={}))
    monkeypatch.setattr(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={}))

    cli._run_gmail_formal_digest_and_output(
        "AM", {"email_sources": {"domains": ["gs.com"], "priority_senders": []}, "gmail": {"label_id": "L1"}}
    )
    out = json.loads(capsys.readouterr().out)
    digest_ids = [e["id"] for e in json.loads(Path(out["output_file"]).read_text(encoding="utf-8"))["emails"]]
    indexed_ids = [e["id"] for e in index.call_args.args[0]]
    labelled_ids = [i for c in label.call_args_list for i in c.args[0]]
    if with_table:
        assert digest_ids == ["g-new"] and indexed_ids == ["g-new"]
        assert sorted(labelled_ids) == ["g-new", "g-seen"]
    else:
        assert digest_ids == ["g-seen", "g-new"] and indexed_ids == ["g-seen", "g-new"]
        assert labelled_ids == ["g-seen", "g-new"]
        assert not cli.DB_PATH.exists()


def test_gmail_dedupe_lookup_failure_keeps_all_mail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l487_dedupe_fail")
    cli.init_feishu_db().close()
    monkeypatch.setattr(
        cli,
        "_filter_gmail_dedupe",
        create_autospec(cli._filter_gmail_dedupe, side_effect=sqlite3.OperationalError("readonly")),
    )
    emails = [{"id": "g-1", "body": "B"}]
    assert cli._drop_feishu_ingested_gmail(emails) == (emails, [])
    assert "WARNING: Feishu dedupe lookup failed (OperationalError)" in capsys.readouterr().err
