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


# ---------------------------------------------------------------------------
# Lane 513: shadow compare completes while execution is still running (before 403)
# ---------------------------------------------------------------------------


def _lane513_identity(owner_id: str, exec_id: str) -> dict[str, str]:
    import uuid

    return {
        "user_id": owner_id,
        "workspace_id": str(uuid.uuid4()),
        "thread_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "turn_origin_automation_id": str(uuid.uuid4()),
        "automation_execution_id": exec_id,
        "trigger_source": "automation",
    }


def _lane513_signed_bundle(
    md_mail: Any,
    *,
    identity: dict[str, str],
    backend: str,
    period: str,
    now_ts: int,
) -> dict[str, Any]:
    spec = md_mail.MAIL_INGEST_BACKEND_SPECS[backend]
    handle = md_mail.sign_mail_exchange_handle(
        {
            "mode": spec.mode,
            "run_mode": spec.run_mode,
            "ingest_backend": spec.ingest_backend,
            "user_id": identity["user_id"],
            "workspace_id": identity["workspace_id"],
            "thread_id": identity["thread_id"],
            "run_id": identity["run_id"],
            "automation_id": identity["turn_origin_automation_id"],
            "execution_id": identity["automation_execution_id"],
            "period": period,
            "bound_provider_account_id": "ou_owner_513",
            "bound_auth_epoch": 1,
            "iat": now_ts,
            "exp": now_ts + 3600,
        }
    )
    return {
        "mode": spec.mode,
        "run_mode": spec.run_mode,
        "production_source": spec.production_source,
        "shadow_source": spec.shadow_source,
        "ingest_backend": spec.ingest_backend,
        "mail_exchange_handle": handle,
        "user_mailbox": {
            "access_token": "user-tok-513",
            "expires_at": now_ts + 3600,
            "mailbox_id": "me",
            "auth_epoch": 1,
            "token_generation": 1,
            "provider_account_id": "ou_owner_513",
        },
        "public_mailbox": (
            {
                "tenant_access_token": "tenant-tok-513",
                "expires_at": now_ts + 3600,
                "mailbox_id": "pub@everflow.test",
            }
            if spec.uses_public_mailbox
            else None
        ),
    }


def _lane513_execution_row(
    identity: dict[str, str],
    *,
    period: str = "AM",
    status: str = "running",
) -> dict[str, Any]:
    return {
        "automation_execution_id": identity["automation_execution_id"],
        "automation_id": identity["turn_origin_automation_id"],
        "status": status,
        "conversation_thread_id": identity["thread_id"],
        "conversation_response_id": identity["run_id"],
        "user_id": identity["user_id"],
        "workspace_id": identity["workspace_id"],
        "name": f"Market Digest {period}",
        "metadata": {
            "report_profile": {
                "profile": f"market-digest-{period.lower()}",
                "report_targets": ["feishu:chat:oc_lane513"],
            }
        },
        "delivery_config": None,
    }


def _lane513_fake_db_connection() -> Any:
    from contextlib import asynccontextmanager

    class _FakeCursor:
        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    class _FakeTx:
        async def __aenter__(self) -> _FakeTx:
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    class _FakeConn:
        def transaction(self) -> _FakeTx:
            return _FakeTx()

        def cursor(self, *, row_factory: Any) -> _FakeCursor:
            _ = row_factory
            return _FakeCursor()

    @asynccontextmanager
    async def _get_db_connection(conn: Any = None):
        _ = conn
        yield _FakeConn()

    return _get_db_connection


@pytest.mark.asyncio
async def test_mail_token_exchange_still_rejects_completed_execution_with_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real-time mail-token authorization is NOT relaxed: calling check_epoch after execution
    completion returns 403 execution_not_running and fails the shadow verdict."""
    import asyncio
    import time
    import uuid
    from collections.abc import Mapping
    from unittest.mock import patch

    import httpx
    from fastapi import FastAPI

    from src.dalton.app import market_digest_mail_router as md_mail_router
    from src.dalton.database import market_digest as md_db
    from src.dalton.integrations import market_digest_mail as md_mail

    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-513-secret")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "shadow_compare_user_only")
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    now_ts = int(time.time())
    ident = _lane513_identity(owner_id, exec_id)
    bundle = _lane513_signed_bundle(
        md_mail, identity=ident, backend="shadow_compare_user_only", period="AM", now_ts=now_ts
    )
    exec_row = _lane513_execution_row(ident, period="AM", status="running")

    async def _load_exec_row(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any] | None:
        _ = (cur, for_update)
        if execution_id != exec_id:
            return None
        return dict(exec_row)

    async def _verify_epoch(**_kwargs: Any) -> dict[str, Any]:
        return {"auth_epoch": 1, "provider_account_id": "ou_owner_513"}

    app = FastAPI()
    app.include_router(md_mail_router.router)
    transport = httpx.ASGITransport(app=app)
    loop = asyncio.get_running_loop()

    async def _call_mail_token_route(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        async with httpx.AsyncClient(transport=transport, base_url="http://backend.local") as client:
            resp = await client.request(
                method,
                url,
                headers=dict(headers),
                json=dict(body) if body is not None else None,
            )
            return resp.status_code, resp.json()

    def _proxy_http_json(
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> tuple[int, dict[str, Any]]:
        _ = timeout
        fut = asyncio.run_coroutine_threadsafe(
            _call_mail_token_route(method, url, headers, body),
            loop,
        )
        return fut.result(timeout=5.0)

    proxy_mod = _load_module("test_uds_proxy_l513_403", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    fmi = _load_module("test_fmi_l513_403", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _setup_cli(tmp_path, monkeypatch, "test_cli_l513_403")
    http_json = create_autospec(proxy_mod._default_http_json, side_effect=_proxy_http_json)
    proxy_srv = proxy_mod.FeishuMailReadOnlyUdsProxy(
        bundle,
        execution_id=exec_id,
        backend_base_url="http://backend.local",
        admin_token="adm-513-secret",
        http_json_fn=http_json,
        clock_fn=create_autospec(time.time, return_value=float(now_ts)),
    )

    with (
        patch("src.dalton.capabilities.has_capability", autospec=True, return_value=True),
        patch.object(
            md_db,
            "get_db_connection",
            create_autospec(md_db.get_db_connection, side_effect=_lane513_fake_db_connection()),
        ),
        patch.object(
            md_db,
            "lock_report_execution",
            create_autospec(md_db.lock_report_execution, side_effect=_load_exec_row),
        ),
        patch.object(
            md_mail,
            "verify_bound_feishu_mail_epoch",
            create_autospec(md_mail.verify_bound_feishu_mail_epoch, side_effect=_verify_epoch),
        ),
    ):
        ok_resp = await md_mail.exchange_market_digest_mail_token(
            mail_exchange_handle=bundle["mail_exchange_handle"],
            check_only=True,
            seen_auth_epoch=1,
            now_ts=float(now_ts),
        )
        assert ok_resp["ok"] is True
        assert ok_resp["epoch_valid"] is True

        running_proxy_resp = await asyncio.to_thread(
            proxy_srv.handle_request,
            {"session_secret": proxy_srv.session_secret, "action": "check_epoch"},
        )
        assert running_proxy_resp == {"ok": True, "status": 200, "epoch_valid": True}

        # Transition execution to completed -> real authorization MUST reject with 403 execution_not_running
        exec_row["status"] = "completed"
        with pytest.raises(md_mail.MailExchangeError) as exc_info:
            await md_mail.exchange_market_digest_mail_token(
                mail_exchange_handle=bundle["mail_exchange_handle"],
                check_only=True,
                seen_auth_epoch=1,
                now_ts=float(now_ts),
            )
        assert exc_info.value.code == "execution_not_running"
        assert exc_info.value.status_code == 403

        # Proxy receives that real 403 from /mail-token -> real authorization (no injected 403)
        proxy_resp = await asyncio.to_thread(
            proxy_srv.handle_request,
            {"session_secret": proxy_srv.session_secret, "action": "check_epoch"},
        )
        assert proxy_resp == {"ok": False, "status": 403, "code": "execution_not_running"}

    msg_ts = int(datetime(2026, 12, 11, 1, 2, tzinfo=UTC).timestamp() * 1000)
    cli_proxy = _scan_proxy(fmi, msg_ts)
    cli_proxy.check_epoch.side_effect = fmi.ProxyCallError.from_response(
        "check_epoch", proxy_resp, default_code="epoch_check_failed"
    )
    summary = cli._finalize_shadow_compare_after_gmail(
        fmi=fmi,
        proxy=cli_proxy,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        shadow_failure_reason=None,
        config=_CFG,
        date_str="2026-12-11",
        period="AM",
        prod_compare_items=_prod_items(fmi, msg_ts),
        prod_coverage=_good_cov(),
        execution_id=exec_id,
    )
    assert summary["all_green"] is False
    assert summary["shadow_error"] == "shadow_epoch_check_failed:ProxyCallError:execution_not_running(status=403)"


@pytest.mark.asyncio
@pytest.mark.parametrize("shadow_backend", ["shadow_compare_user_only", "shadow_compare"])
async def test_shadow_compare_completes_before_execution_finishes_in_new_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shadow_backend: str,
) -> None:
    """In the new order, market_digest_inputs(action='prepare') finishes Feishu token acquisition,
    shadow scan, real-time check_epoch mail-token exchange, report write, and verdict write BEFORE
    returning — so even if the execution transitions to 'completed' immediately after prepare,
    the verdict is already green and never hits 403 execution_not_running."""
    import asyncio
    import time
    import uuid
    from collections.abc import Mapping
    from datetime import timedelta, timezone
    from unittest.mock import patch

    from scripts.dalton.bridge_subprocess_env import build_nonarchive_subprocess_env
    from src.dalton.database import market_digest as md_db
    from src.dalton.integrations import market_digest_mail as md_mail
    from src.dalton.tools import market_digest_tools as md_tools

    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-513-secret")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", shadow_backend)
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "pub@everflow.test")
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        monkeypatch.syspath_prepend(str(RUNTIME_SCRIPTS_DIR))

    root = tmp_path / f"l513_{shadow_backend}"
    skill_dir = root / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    digest_out = skill_dir / "output"
    digest_out.mkdir(parents=True)
    tmtb_out = root / "tmtb_out"
    tmtb_out.mkdir(parents=True)
    tmtb_script = root / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(root))

    mdi = _load_module(f"test_mdi_l513_{shadow_backend}", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module(f"test_bridge_l513_{shadow_backend}", SCRIPTS_DIR / "researchdata_bridge.py")
    proxy_mod = _load_module(f"test_proxy_l513_{shadow_backend}", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    cli = _setup_cli(root, monkeypatch, f"test_cli_l513_{shadow_backend}")
    fmi = cli.feishu_ingest_helpers()

    hkt = timezone(timedelta(hours=8))
    now_hkt = datetime(2026, 12, 11, 9, 5, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ts = int(now_hkt.timestamp())
    msg_ts_ms = int((now_hkt - timedelta(minutes=2)).timestamp() * 1000)

    ident = _lane513_identity(owner_id, exec_id)
    signed_bundle = _lane513_signed_bundle(
        md_mail, identity=ident, backend=shadow_backend, period="AM", now_ts=now_ts
    )

    exec_row = _lane513_execution_row(ident, period="AM", status="running")
    timeline: list[str] = []
    mail_token_statuses: list[int] = []
    loop = asyncio.get_running_loop()

    async def _load_exec_row(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any] | None:
        _ = (cur, for_update)
        if execution_id != exec_id:
            return None
        return dict(exec_row)

    async def _verify_epoch(**_kwargs: Any) -> dict[str, Any]:
        return {"auth_epoch": 1, "provider_account_id": "ou_owner_513"}

    eml_bytes = (
        b"From: analyst@gs.com\r\nSubject: AM Note\r\nMessage-ID: <l513-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nLANE513_BODY"
    )
    raw_eml_b64 = base64.urlsafe_b64encode(eml_bytes).decode("ascii")

    def _proxy_http_json(
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> tuple[int, dict[str, Any]]:
        _ = (method, headers, timeout)
        if url.endswith("/api/v1/dalton/internal/market-digest/mail-token"):
            assert body is not None
            timeline.append(f"mail_token_exchange:{exec_row['status']}")
            fut = asyncio.run_coroutine_threadsafe(
                md_mail.exchange_market_digest_mail_token(
                    mail_exchange_handle=str(body["mail_exchange_handle"]),
                    refresh_user=bool(body.get("refresh_user", False)),
                    refresh_tenant=bool(body.get("refresh_tenant", False)),
                    check_only=bool(body.get("check_only", False)),
                    seen_auth_epoch=body.get("seen_auth_epoch"),
                    seen_token_generation=body.get("seen_token_generation"),
                    now_ts=float(now_ts),
                ),
                loop,
            )
            try:
                res = fut.result(timeout=5.0)
            except md_mail.MailExchangeError as exc:
                mail_token_statuses.append(exc.status_code)
                return exc.status_code, {"detail": {"code": exc.code, "message": exc.message}}
            mail_token_statuses.append(200)
            return 200, res
        if "/messages?" in url:
            # Public mailbox has no funda-ai email; user mailbox has the single sales-note email.
            if "/user_mailboxes/me/" in url:
                return 200, {"code": 0, "data": {"items": ["fm-l513-1"], "has_more": False, "page_token": ""}}
            return 200, {"code": 0, "data": {"items": [], "has_more": False, "page_token": ""}}
        if "/messages/fm-l513-1" in url:
            return 200, {
                "code": 0,
                "data": {
                    "message": {
                        "message_id": "fm-l513-1",
                        "internal_date": str(msg_ts_ms),
                        "raw": raw_eml_b64,
                    }
                },
            }
        return 404, {"code": -1, "error": "unexpected_url"}

    prep_cfg = mdi.PrepareConfig(
        state_root=root / "state",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=digest_out,
        tmtb_output_dir=tmtb_out,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )

    active_proxy: list[Any] = []

    def _runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes)
        if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
            timeline.append(f"shadow_cli:{exec_row['status']}")
            assert input_bytes is not None
            proxy_desc = json.loads(input_bytes.decode("utf-8"))
            client = fmi.FeishuMailProxyClient(proxy_desc)
            uds_srv = active_proxy[-1]

            def _in_process_call(
                *,
                action: str,
                mailbox: str = "",
                params: Mapping[str, Any] | None = None,
                timeout: float = 35.0,
            ) -> dict[str, Any]:
                _ = timeout
                return uds_srv.handle_request(
                    {
                        "session_secret": uds_srv.session_secret,
                        "action": action,
                        "mailbox": mailbox,
                        "params": dict(params) if params is not None else {},
                    }
                )

            client.call = create_autospec(client.call, side_effect=_in_process_call)
            shadow_src = "user_only" if shadow_backend == "shadow_compare_user_only" else "dual_feishu"
            prod_items = [
                {
                    "id": "g-l513-1",
                    "source_type": "sales-notes",
                    "rfc_message_id": "l513-1@gs.com",
                    "body_sha256": fmi.canonical_body_sha256("LANE513_BODY"),
                    "image_count": 0,
                    "internal_date_ms": msg_ts_ms,
                }
            ]
            summary = cli._finalize_shadow_compare_after_gmail(
                fmi=fmi,
                proxy=client,
                shadow_source=shadow_src,
                ingest_backend=shadow_backend,
                shadow_failure_reason=None,
                config={
                    "email_sources": {"domains": ["gs.com"], "priority_senders": []},
                    "feishu_mail": {"user_folders": ["INBOX"], "public_folders": ["INBOX"]},
                },
                date_str=today_hkt,
                period="AM",
                prod_compare_items=prod_items,
                prod_coverage=_good_cov(),
                execution_id=exec_id,
                inputs_state_root=str(prep_cfg.state_root),
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "date": today_hkt, "period": "AM", "shadow_compare": summary}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=81003,
                still_running=False,
            )
        if "market_digest_cli.py" in argv[1]:
            timeline.append(f"gmail_formal:{exec_row['status']}")
            if on_spawn:
                on_spawn(81001)
            snap = digest_out / f"digest_{today_hkt}_AM.json"
            snap.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": today_hkt,
                        "period": "AM",
                        "mail_fetch": _good_cov(),
                        "emails": [
                            {
                                "id": "g-l513-1",
                                "from": "analyst@gs.com",
                                "subject": "AM Note",
                                "date": today_hkt,
                                "body": "LANE513_BODY",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {"ok": True, "status": "emails_fetched", "date": today_hkt, "period": "AM", "count": 1, "output_file": str(snap)}
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=81001,
                still_running=False,
            )
        if on_spawn:
            on_spawn(81002)
        t_snap = tmtb_out / f"tmtb_{today_hkt}_AM.json"
        t_snap.write_text(
            json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "docs": [], "pending_snippets": []}),
            encoding="utf-8",
        )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "output_file": str(t_snap)}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=81002,
            still_running=False,
        )

    env_builder_mock = create_autospec(build_nonarchive_subprocess_env, return_value={})
    runner_mock = create_autospec(mdi.run_json_command, side_effect=_runner)
    proxy_http_json_mock = create_autospec(proxy_mod._default_http_json, side_effect=_proxy_http_json)
    proxy_clock_mock = create_autospec(time.time, return_value=float(now_ts))

    def _start_real_uds_proxy(
        mail_bundle: Mapping[str, Any],
        *,
        execution_id: str,
        backend_base_url: str,
        admin_token: str,
    ) -> tuple[Any, bytes]:
        uds = proxy_mod.FeishuMailReadOnlyUdsProxy(
            mail_bundle,
            execution_id=execution_id,
            backend_base_url=backend_base_url or "http://backend.local",
            admin_token=admin_token or "adm-513-secret",
            http_json_fn=proxy_http_json_mock,
            clock_fn=proxy_clock_mock,
        )
        active_proxy.append(uds)
        desc = uds.child_descriptor()
        return uds, (json.dumps(desc, ensure_ascii=False) + "\n").encode("utf-8")

    cfg_stub = SimpleNamespace(
        market_digest_state_root=prep_cfg.state_root,
        market_digest_prepare_config=root / "prep.json",
        backend_internal_url="http://backend.local",
        admin_token="adm-513-secret",
    )
    server_obj = object.__new__(bridge_mod.ResearchDataBridge)
    server_obj.cfg = cfg_stub

    def _bridge_prep(loaded_cfg: Any, per: str, eid: str, **kw: Any) -> dict[str, Any]:
        return mdi.prepare_execution_inputs(
            loaded_cfg, per, eid, now=now_hkt, runner=runner_mock, env_builder=env_builder_mock, **kw
        )

    def _bridge_shadow(loaded_cfg: Any, per: str, eid: str, **kw: Any) -> dict[str, Any]:
        with patch.object(
            mdi,
            "_start_mail_uds_proxy",
            create_autospec(mdi._start_mail_uds_proxy, side_effect=_start_real_uds_proxy),
        ):
            return mdi.run_shadow_compare_inputs(
                loaded_cfg, per, eid, now=now_hkt, runner=runner_mock, env_builder=env_builder_mock, **kw
            )

    async def _post_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
        _ = timeout
        if path == "/internal/market-digest/prepare":
            return await server_obj.handle_market_digest_prepare(dict(body))
        return await server_obj.handle_market_digest_shadow_compare(dict(body))

    async def _build_bundle(*_a: Any, **_kw: Any) -> dict[str, Any]:
        timeline.append(f"build_mail_bundle:{exec_row['status']}")
        return dict(signed_bundle)

    tool_obj = md_tools.create_market_digest_tools()[0]
    with (
        patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
        patch.object(bridge_mod, "_call_prepare_execution_inputs", create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_prep)),
        patch.object(bridge_mod, "_call_run_shadow_compare_inputs", create_autospec(bridge_mod._call_run_shadow_compare_inputs, side_effect=_bridge_shadow)),
        patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident)),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(md_tools, "build_market_digest_mail_bundle", create_autospec(md_tools.build_market_digest_mail_bundle, side_effect=_build_bundle)),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_post_bridge)),
        patch.object(md_db, "get_db_connection", create_autospec(md_db.get_db_connection, side_effect=_lane513_fake_db_connection())),
        patch.object(md_db, "lock_report_execution", create_autospec(md_db.lock_report_execution, side_effect=_load_exec_row)),
        patch.object(md_mail, "verify_bound_feishu_mail_epoch", create_autospec(md_mail.verify_bound_feishu_mail_epoch, side_effect=_verify_epoch)),
    ):
        prep_res = json.loads(
            await tool_obj.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
        )
        timeline.append(f"prepare_returned:{exec_row['status']}")

        # Verdict MUST already be written & green BEFORE the execution transitions to completed!
        verdict_path = fmi.shadow_verdicts_dir(root) / f"verdict_{exec_id}.json"
        assert verdict_path.is_file(), "Shadow verdict must be written before prepare returns"
        verdict_doc = json.loads(verdict_path.read_text(encoding="utf-8"))

        # Immediately complete the execution (simulating fast SKIP or report completion)
        exec_row["status"] = "completed"
        timeline.append("execution_completed")

        # Post-completion token exchange STILL fails closed with 403 execution_not_running via real auth
        with pytest.raises(md_mail.MailExchangeError) as exc_info:
            await md_mail.exchange_market_digest_mail_token(
                mail_exchange_handle=signed_bundle["mail_exchange_handle"],
                check_only=True,
                seen_auth_epoch=1,
                now_ts=float(now_ts),
            )
        assert exc_info.value.code == "execution_not_running"
        assert exc_info.value.status_code == 403

    assert prep_res["ok"] is True
    assert prep_res["usable"] is True
    assert prep_res["preparation_status"] == "ready"
    assert verdict_doc["verdict"] == "green", verdict_doc
    assert mail_token_statuses == [200]
    assert timeline == [
        "gmail_formal:running",
        "build_mail_bundle:running",
        "shadow_cli:running",
        "mail_token_exchange:running",
        "prepare_returned:running",
        "execution_completed",
    ]
    assert verdict_doc["verdict"] == "green"
    assert verdict_doc["ok"] is True
    assert verdict_doc["all_green"] is True
    assert verdict_doc["report_written"] is True
    assert verdict_doc["reason"] is None
    assert verdict_doc["all_green_reasons"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["token_timeout", "token_error", "shadow_http_error"])
async def test_shadow_failure_during_prepare_never_breaks_formal_gmail_response(
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """Awaiting shadow compare inside prepare still isolates token/shadow failures from Gmail formal output."""
    import uuid
    from collections.abc import Mapping
    from unittest.mock import patch

    from src.dalton.integrations import market_digest_mail as md_mail
    from src.dalton.tools import market_digest_tools as md_tools

    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "shadow_compare_user_only")
    ident = _lane513_identity(owner_id, exec_id)
    today_hkt = "2026-12-11"
    posted_paths: list[str] = []

    async def _fake_post(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
        _ = (body, timeout)
        posted_paths.append(path)
        if path == "/internal/market-digest/shadow-compare":
            if failure_mode == "shadow_http_error":
                raise RuntimeError("bridge down")
            return 200, {"ok": True, "shadow_compare": {"ok": False, "failed": True}}
        return 200, {
            "ok": True,
            "usable": True,
            "preparation_status": "ready",
            "period": "AM",
            "started_hkt_date": today_hkt,
            "authoritative_date": today_hkt,
            "execution_id": "a" * 32,
            "automation_execution_id": exec_id,
            "batch_id": f"AM/{today_hkt}",
            "hashes": {"input_sha256": "b" * 64},
        }

    async def _fake_bundle(*_a: Any, **_kw: Any) -> dict[str, Any]:
        if failure_mode == "token_timeout":
            raise TimeoutError("slow token")
        if failure_mode == "token_error":
            raise md_mail.MailExchangeError("owner_disconnected", "Disconnected")
        return {
            "mode": "user_only",
            "run_mode": "shadow",
            "production_source": "legacy_gws",
            "shadow_source": "user_only",
            "ingest_backend": "shadow_compare_user_only",
            "mail_exchange_handle": "h.s",
            "user_mailbox": {"access_token": "u", "expires_at": 9_999_999_999, "mailbox_id": "me", "auth_epoch": 1, "token_generation": 1},
            "public_mailbox": None,
        }

    tool_obj = md_tools.create_market_digest_tools()[0]
    with (
        patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident)),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(md_tools, "authorize_market_digest_execution", create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True})),
        patch.object(md_tools, "build_market_digest_mail_bundle", create_autospec(md_tools.build_market_digest_mail_bundle, side_effect=_fake_bundle)),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_fake_post)),
    ):
        res = json.loads(
            await tool_obj.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
        )

    assert res["ok"] is True
    assert res["usable"] is True
    assert res["preparation_status"] == "ready"
    assert posted_paths == ["/internal/market-digest/prepare", "/internal/market-digest/shadow-compare"]


# ---------------------------------------------------------------------------
# Lane 532: host shadow timeout ceiling + shadow-only post-completion grace
# ---------------------------------------------------------------------------


def test_host_shadow_subprocess_timeout_stays_below_backend_http_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host shadow scan timeout is capped below backend _SHADOW_HTTP_TIMEOUT_S (600s)
    so prepare cannot time out and detach a host shadow subprocess past completion."""
    from src.dalton.tools import market_digest_tools as md_tools

    mdi = _load_module("test_mdi_l532_timeout", SCRIPTS_DIR / "market_digest_inputs.py")
    monkeypatch.setenv("MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS", "900")
    scan_s = mdi._resolve_shadow_scan_timeout_seconds(None)
    subproc_s = mdi._shadow_subprocess_timeout_seconds(None)
    assert scan_s == mdi.MAX_SHADOW_SCAN_TIMEOUT_SECONDS == 540.0
    assert subproc_s == 555.0
    assert subproc_s < md_tools._SHADOW_HTTP_TIMEOUT_S

    monkeypatch.delenv("MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS", raising=False)
    skill_dir = tmp_path / "skill"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    (skill_dir / "config.json").write_text(
        json.dumps({"feishu_mail": {"shadow_scan_timeout_seconds": 1200}}),
        encoding="utf-8",
    )
    tmtb_script = tmp_path / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    cfg = mdi.PrepareConfig(
        state_root=tmp_path / "state",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    assert mdi._resolve_shadow_scan_timeout_seconds(cfg) == 540.0
    assert mdi._shadow_subprocess_timeout_seconds(cfg, scan_timeout_seconds=1200.0) == 555.0


@pytest.mark.asyncio
@pytest.mark.parametrize("shadow_backend", ["shadow_compare_user_only", "shadow_compare"])
async def test_shadow_mail_token_exchange_before_and_within_post_completion_grace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shadow_backend: str,
) -> None:
    """Shadow-only personal-mailbox read-only mail-token exchange succeeds while running AND
    within 10 minutes of DB-clock execution completion (e.g. +41s), then fails closed past
    10 minutes or when the execution did not complete."""
    import asyncio
    import time
    import uuid
    from collections.abc import Mapping
    from datetime import timedelta
    from unittest.mock import patch

    import httpx
    from fastapi import FastAPI

    from src.dalton.app import market_digest_mail_router as md_mail_router
    from src.dalton.database import automation_reports as reports_db
    from src.dalton.database import market_digest as md_db
    from src.dalton.integrations import market_digest_mail as md_mail

    # DB clock drives the grace window in SQL (no worker time.time() comparison)
    assert "NOW() - completed_at" in reports_db._LOCK_EXECUTION_FOR_SHARE_SQL
    assert "NOW() - completed_at" in reports_db._LOCK_EXECUTION_FOR_UPDATE_SQL

    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-532-secret")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", shadow_backend)
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "pub@everflow.test")
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)

    now_ts = int(time.time())
    ident = _lane513_identity(owner_id, exec_id)
    bundle = _lane513_signed_bundle(
        md_mail, identity=ident, backend=shadow_backend, period="PM", now_ts=now_ts
    )
    exec_row = _lane513_execution_row(ident, period="PM", status="running")
    exec_row["completed_age_seconds"] = None

    async def _load_exec_row(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any] | None:
        _ = (cur, for_update)
        if execution_id != exec_id:
            return None
        return dict(exec_row)

    async def _verify_epoch(**_kwargs: Any) -> Any:
        return SimpleNamespace(auth_epoch=1, provider_account_id="ou_owner_513", token_generation=1)

    fresh_token = SimpleNamespace(
        access_token="user-tok-refreshed-532",
        expires_at=datetime.fromtimestamp(now_ts + 7200, tz=UTC),
        auth_epoch=1,
        token_generation=2,
        provider_account_id="ou_owner_513",
    )

    app = FastAPI()
    app.include_router(md_mail_router.router)
    transport = httpx.ASGITransport(app=app)
    loop = asyncio.get_running_loop()

    async def _call_mail_token_route(
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None,
    ) -> tuple[int, dict[str, Any]]:
        async with httpx.AsyncClient(transport=transport, base_url="http://backend.local") as client:
            resp = await client.request(
                method,
                url,
                headers=dict(headers),
                json=dict(body) if body is not None else None,
            )
            return resp.status_code, resp.json()

    def _proxy_http_json(
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body: Mapping[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> tuple[int, dict[str, Any]]:
        _ = timeout
        fut = asyncio.run_coroutine_threadsafe(
            _call_mail_token_route(method, url, headers, body),
            loop,
        )
        return fut.result(timeout=5.0)

    proxy_mod = _load_module(f"test_uds_proxy_l532_{shadow_backend}", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    fmi = _load_module(f"test_fmi_l532_{shadow_backend}", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _setup_cli(tmp_path, monkeypatch, f"test_cli_l532_{shadow_backend}")
    http_json = create_autospec(proxy_mod._default_http_json, side_effect=_proxy_http_json)
    proxy_srv = proxy_mod.FeishuMailReadOnlyUdsProxy(
        bundle,
        execution_id=exec_id,
        backend_base_url="http://backend.local",
        admin_token="adm-532-secret",
        http_json_fn=http_json,
        clock_fn=create_autospec(time.time, return_value=float(now_ts)),
    )

    with (
        patch("src.dalton.capabilities.has_capability", autospec=True, return_value=True),
        patch.object(
            md_db,
            "get_db_connection",
            create_autospec(md_db.get_db_connection, side_effect=_lane513_fake_db_connection()),
        ),
        patch.object(
            md_db,
            "lock_report_execution",
            create_autospec(md_db.lock_report_execution, side_effect=_load_exec_row),
        ),
        patch.object(
            md_mail,
            "verify_bound_feishu_mail_epoch",
            create_autospec(md_mail.verify_bound_feishu_mail_epoch, side_effect=_verify_epoch),
        ),
        patch.object(
            md_mail,
            "ensure_fresh_access_token",
            create_autospec(md_mail.ensure_fresh_access_token, return_value=fresh_token),
        ),
        patch.object(
            md_mail.integrations_db,
            "is_integration_epoch_revoked",
            create_autospec(md_mail.integrations_db.is_integration_epoch_revoked, return_value=False),
        ),
    ):
        # 1. Before execution finishes (running) -> succeeds
        running_resp = await md_mail.exchange_market_digest_mail_token(
            mail_exchange_handle=bundle["mail_exchange_handle"],
            check_only=True,
            seen_auth_epoch=1,
            now_ts=float(now_ts),
        )
        assert running_resp["ok"] is True
        assert running_resp["epoch_valid"] is True

        # 2. 41s after execution completed (DB clock) -> personal read-only check_epoch + refresh succeed
        exec_row["status"] = "completed"
        exec_row["completed_age_seconds"] = 41.0
        grace_check = await md_mail.exchange_market_digest_mail_token(
            mail_exchange_handle=bundle["mail_exchange_handle"],
            check_only=True,
            seen_auth_epoch=1,
            now_ts=float(now_ts),
        )
        assert grace_check["ok"] is True
        assert grace_check["epoch_valid"] is True

        grace_refresh = await md_mail.exchange_market_digest_mail_token(
            mail_exchange_handle=bundle["mail_exchange_handle"],
            refresh_user=True,
            seen_auth_epoch=1,
            seen_token_generation=1,
            now_ts=float(now_ts),
        )
        assert grace_refresh["ok"] is True
        assert grace_refresh["user_mailbox"]["access_token"] == "user-tok-refreshed-532"

        # Proxy check_epoch through FastAPI route also succeeds +41s after completion
        proxy_resp = await asyncio.to_thread(
            proxy_srv.handle_request,
            {"session_secret": proxy_srv.session_secret, "action": "check_epoch"},
        )
        assert proxy_resp == {"ok": True, "status": 200, "epoch_valid": True}

        # Formal authorize_market_digest_execution (default grace=0) STILL rejects completed!
        formal_auth = await md_db.authorize_market_digest_execution(
            user_id=ident["user_id"],
            workspace_id=ident["workspace_id"],
            thread_id=ident["thread_id"],
            run_id=ident["run_id"],
            automation_id=ident["turn_origin_automation_id"],
            execution_id=exec_id,
            period="PM",
        )
        assert formal_auth["ok"] is False
        assert formal_auth["code"] == "execution_not_running"

        # 3. Past 10-minute grace window (+601s) -> shadow exchange rejects with 403 execution_not_running
        exec_row["completed_age_seconds"] = 601.0
        with pytest.raises(md_mail.MailExchangeError) as exc_expired:
            await md_mail.exchange_market_digest_mail_token(
                mail_exchange_handle=bundle["mail_exchange_handle"],
                check_only=True,
                seen_auth_epoch=1,
                now_ts=float(now_ts),
            )
        assert exc_expired.value.code == "execution_not_running"
        assert exc_expired.value.status_code == 403

        # 4. Failed execution within 10 minutes -> STILL rejects with 403 execution_not_running
        exec_row["status"] = "failed"
        exec_row["completed_age_seconds"] = 41.0
        with pytest.raises(md_mail.MailExchangeError) as exc_failed:
            await md_mail.exchange_market_digest_mail_token(
                mail_exchange_handle=bundle["mail_exchange_handle"],
                check_only=True,
                seen_auth_epoch=1,
                now_ts=float(now_ts),
            )
        assert exc_failed.value.code == "execution_not_running"
        assert exc_failed.value.status_code == 403

    # End-to-end shadow finalize sees all_green=True when proxy check_epoch succeeds within grace
    msg_ts = int((datetime.fromtimestamp(now_ts, tz=UTC) - timedelta(minutes=2)).timestamp() * 1000)
    cli_proxy = _scan_proxy(fmi, msg_ts)
    cli_proxy.check_epoch.return_value = proxy_resp
    summary = cli._finalize_shadow_compare_after_gmail(
        fmi=fmi,
        proxy=cli_proxy,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        shadow_failure_reason=None,
        config=_CFG,
        date_str="2026-12-11",
        period="PM",
        prod_compare_items=_prod_items(fmi, msg_ts),
        prod_coverage=_good_cov(),
        execution_id=exec_id,
    )
    assert summary["all_green"] is True
    assert summary.get("shadow_error") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_user", [False, True])
async def test_shadow_grace_rejects_app_level_tenant_token_refresh(
    monkeypatch: pytest.MonkeyPatch,
    refresh_user: bool,
) -> None:
    """Post-completion grace is strictly limited to personal-mailbox read-only tokens:
    any request asking for app-level tenant_access_token (refresh_tenant=True) still requires
    the execution to be running and is rejected with 403 execution_not_running after completion."""
    import time
    import uuid
    from unittest.mock import patch

    from src.dalton.database import market_digest as md_db
    from src.dalton.integrations import feishu_mail as feishu_mail_mod
    from src.dalton.integrations import market_digest_mail as md_mail

    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-532-secret")
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "pub@everflow.test")
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)

    now_ts = int(time.time())
    ident = _lane513_identity(owner_id, exec_id)
    bundle = _lane513_signed_bundle(
        md_mail, identity=ident, backend="shadow_compare", period="PM", now_ts=now_ts
    )
    exec_row = _lane513_execution_row(ident, period="PM", status="completed")
    exec_row["completed_age_seconds"] = 41.0

    async def _load_exec_row(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any] | None:
        _ = (cur, for_update)
        return dict(exec_row) if execution_id == exec_id else None

    pub_client = create_autospec(feishu_mail_mod.FeishuPublicMailboxClientProtocol, instance=True)
    pub_client.mailbox_id = "pub@everflow.test"

    with (
        patch.object(
            md_db,
            "get_db_connection",
            create_autospec(md_db.get_db_connection, side_effect=_lane513_fake_db_connection()),
        ),
        patch.object(
            md_db,
            "lock_report_execution",
            create_autospec(md_db.lock_report_execution, side_effect=_load_exec_row),
        ),
    ):
        with pytest.raises(md_mail.MailExchangeError) as exc_info:
            await md_mail.exchange_market_digest_mail_token(
                mail_exchange_handle=bundle["mail_exchange_handle"],
                refresh_user=refresh_user,
                refresh_tenant=True,
                seen_auth_epoch=1,
                seen_token_generation=1,
                public_client=pub_client,
                now_ts=float(now_ts),
            )
    assert exc_info.value.code == "execution_not_running"
    assert exc_info.value.status_code == 403
    assert pub_client.get_tenant_access_token.await_count == 0


def test_shadow_only_backend_predicate_has_single_source_of_truth() -> None:
    """Both market_digest_tools and market_digest_mail share is_shadow_only_ingest_backend
    derived from MAIL_INGEST_BACKEND_SPECS (no duplicate hardcoded backend set)."""
    from src.dalton.integrations import market_digest_mail as md_mail
    from src.dalton.tools import market_digest_tools as md_tools

    assert not hasattr(md_tools, "_GMAIL_PROD_SHADOW_BACKENDS")
    assert md_tools.is_shadow_only_ingest_backend is md_mail.is_shadow_only_ingest_backend
    assert md_mail.is_shadow_only_ingest_backend("shadow_compare") is True
    assert md_mail.is_shadow_only_ingest_backend("shadow_compare_user_only") is True
    assert md_mail.is_shadow_only_ingest_backend("feishu_user_prod_plus_public_shadow") is False
    assert md_mail.is_shadow_only_ingest_backend("feishu_user_only") is False
    assert md_mail.is_shadow_only_ingest_backend("feishu_mail") is False
    assert md_mail.is_shadow_only_ingest_backend("legacy_gws") is False
    assert md_mail.is_shadow_only_ingest_backend("legacy_gws_plus_feishu_public") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "formal_backend",
    ["feishu_user_only", "feishu_mail", "feishu_user_prod_plus_public_shadow"],
)
async def test_formal_mail_token_exchange_still_requires_running_even_within_grace(
    monkeypatch: pytest.MonkeyPatch,
    formal_backend: str,
) -> None:
    """Formal Feishu production modes (including hybrid feishu_user_prod_plus_public_shadow)
    never receive the shadow-only post-completion grace window and reject completed executions."""
    import time
    import uuid
    from unittest.mock import patch

    from src.dalton.database import market_digest as md_db
    from src.dalton.integrations import market_digest_mail as md_mail

    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-532-secret")
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "pub@everflow.test")
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)

    now_ts = int(time.time())
    ident = _lane513_identity(owner_id, exec_id)
    bundle = _lane513_signed_bundle(
        md_mail, identity=ident, backend=formal_backend, period="PM", now_ts=now_ts
    )
    exec_row = _lane513_execution_row(ident, period="PM", status="completed")
    exec_row["completed_age_seconds"] = 10.0

    async def _load_exec_row(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any] | None:
        _ = (cur, for_update)
        return dict(exec_row) if execution_id == exec_id else None

    with (
        patch.object(
            md_db,
            "get_db_connection",
            create_autospec(md_db.get_db_connection, side_effect=_lane513_fake_db_connection()),
        ),
        patch.object(
            md_db,
            "lock_report_execution",
            create_autospec(md_db.lock_report_execution, side_effect=_load_exec_row),
        ),
    ):
        with pytest.raises(md_mail.MailExchangeError) as exc_info:
            await md_mail.exchange_market_digest_mail_token(
                mail_exchange_handle=bundle["mail_exchange_handle"],
                check_only=True,
                seen_auth_epoch=1,
                now_ts=float(now_ts),
            )
    assert exc_info.value.code == "execution_not_running"
    assert exc_info.value.status_code == 403


