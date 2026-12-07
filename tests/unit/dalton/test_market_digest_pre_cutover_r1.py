"""Pre-cutover Round 1 regression tests for A1-A8 (shadow reconciliation anti-false-green)
and B1-B6 (Feishu formal production mode data safety).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch
import uuid

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton"
RUNTIME_SCRIPTS_DIR = SCRIPTS_DIR / "research_runtime" / "scripts"
CLI_SCRIPT = SCRIPTS_DIR / "research_runtime" / "skills" / "market-digest" / "scripts" / "market_digest_cli.py"
PROBE_SCRIPT = SCRIPTS_DIR / "ops" / "gws_migration_probe.py"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _good_cov(pages: int = 1, listed: int = 1) -> dict[str, Any]:
    return {
        "pages": pages,
        "listed": listed,
        "more_unfetched": False,
        "failed_reads": 0,
    }


def _make_prepare_config(mdi: Any, root: Path) -> Any:
    skill_dir = root / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    digest_out = skill_dir / "output"
    digest_out.mkdir(parents=True, exist_ok=True)
    tmtb_out = root / "tmtb_out"
    tmtb_out.mkdir(parents=True, exist_ok=True)
    tmtb_script = root / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    return mdi.PrepareConfig(
        state_root=root / "state",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=digest_out,
        tmtb_output_dir=tmtb_out,
    )


# ===========================================================================
# Group A: Shadow reconciliation must never produce false-green reports
# ===========================================================================


def test_a1_shadow_duplicate_conflict_and_gmail_duplicate_id_fail_and_pair_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A1:
    - Feishu duplicate (mailbox_key, feishu_message_id) folds ONLY when all 4 fields match
      (body_sha256, rfc_message_id, source_type, image_count).
    - Any conflict across those 4 fields writes `shadow_duplicate_message_conflict` and fails.
    - Duplicate Gmail ID in prod_items records failure and each unique ID is paired at most once.
    - CLI `_run_feishu_shadow_mailboxes` must NOT silently drop conflicting duplicates across folders.
    """
    fmi = _load_module("test_fmi_a1", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_a1", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)

    sha_a = fmi.canonical_body_sha256("BODY_A")
    sha_b = fmi.canonical_body_sha256("BODY_B")

    # 1. Identical Feishu duplicate across two folders folds cleanly -> all_green=True
    rep_fold = fmi.build_shadow_compare_report(
        shadow_items=[
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-1",
                "source_type": "sales-notes",
                "rfc_message_id": "rfc-1@gs.com",
                "body_sha256": sha_a,
                "image_count": 1,
            },
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-1",
                "source_type": "sales-notes",
                "rfc_message_id": "<RFC-1@GS.COM>",
                "body_sha256": sha_a,
                "image_count": 1,
            },
        ],
        prod_items=[
            {
                "id": "g-1",
                "source_type": "sales-notes",
                "rfc_message_id": "rfc-1@gs.com",
                "body_sha256": sha_a,
                "image_count": 1,
            }
        ],
        date_str="2026-12-01",
        period="AM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=_good_cov(2, 2),
        prod_coverage=_good_cov(1, 1),
        shift_succeeded=True,
        execution_id="exec-a1-fold",
    )
    assert rep_fold["all_green"] is True
    assert rep_fold["shadow_total"] == 1
    assert rep_fold["matched_by_rfc"] == 1

    # 2. Conflicting Feishu duplicate on each of the 4 fields -> shadow_duplicate_message_conflict
    base_item = {
        "mailbox_key": "user",
        "feishu_message_id": "fm-dup",
        "source_type": "sales-notes",
        "rfc_message_id": "rfc-dup@gs.com",
        "body_sha256": sha_a,
        "image_count": 1,
    }
    for field_name, alt_val in [
        ("body_sha256", sha_b),
        ("rfc_message_id", "rfc-other@gs.com"),
        ("source_type", "funda-ai"),
        ("image_count", 2),
    ]:
        conflict_item = {**base_item, field_name: alt_val}
        rep_conf = fmi.build_shadow_compare_report(
            shadow_items=[base_item, conflict_item],
            prod_items=[
                {
                    "id": "g-dup",
                    "source_type": "sales-notes",
                    "rfc_message_id": "rfc-dup@gs.com",
                    "body_sha256": sha_a,
                    "image_count": 1,
                }
            ],
            date_str="2026-12-01",
            period="AM",
            ingest_backend="shadow_compare_user_only",
            shadow_coverage=_good_cov(2, 2),
            prod_coverage=_good_cov(1, 1),
            shift_succeeded=True,
            execution_id=f"exec-a1-conf-{field_name}",
        )
        assert rep_conf["all_green"] is False, f"expected conflict failure on {field_name}"
        assert "shadow_duplicate_message_conflict" in rep_conf["all_green_reasons"]
        assert fmi.is_shadow_report_eligible_green(rep_conf) is False

    # 3. CLI multi-folder scan where same feishu_message_id returns different body on 2nd folder
    #    MUST NOT silently drop the 2nd copy -> must record shadow_duplicate_message_conflict!
    import base64

    eml_1 = (
        b"From: analyst@gs.com\r\nSubject: Note\r\nMessage-ID: <m1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nBODY_V1"
    )
    eml_2 = (
        b"From: analyst@gs.com\r\nSubject: Note\r\nMessage-ID: <m1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nBODY_V2_DIFFERENT"
    )
    get_calls = {"n": 0}
    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    def _list_msgs(mb: str, folder_id: str, page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (mb, folder_id, page_size, page_token)
        return {"items": ["fm-cross"], "has_more": False, "page_token": ""}

    def _get_msg(mb: str, mid: str) -> dict[str, Any]:
        _ = (mb, mid)
        get_calls["n"] += 1
        raw = eml_1 if get_calls["n"] == 1 else eml_2
        return {
            "message_id": mid,
            "internal_date": str(now_ms),
            "raw": base64.urlsafe_b64encode(raw).decode("ascii"),
        }

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-a1-cli"
    proxy.list_messages.side_effect = _list_msgs
    proxy.get_message.side_effect = _get_msg

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX", "ARCHIVE"]},
    }
    prod_compare = [
        {
            "id": "g-cross",
            "source_type": "sales-notes",
            "rfc_message_id": "m1@gs.com",
            "body_sha256": fmi.canonical_body_sha256("BODY_V1"),
            "image_count": 0,
        }
    ]
    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config=cfg,
        date_str="2026-12-01",
        period="AM",
        prod_compare_items=prod_compare,
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=False,
        execution_id="exec-a1-cli",
    )
    assert summary["all_green"] is False
    assert "shadow_duplicate_message_conflict" in summary["all_green_reasons"]


def test_a2_rfc_exhausted_not_reused_and_feishu_only_fails_report() -> None:
    """A2:
    - When RFC candidates in prod are exhausted, extra Feishu messages MUST go to
      `feishu_only_messages` instead of reusing `rfc_candidates[0]`.
    - Any unmatched message on EITHER side (`prod_only_messages` OR `feishu_only_messages`)
      records an explicit failure reason and makes `all_green=False`.
    """
    fmi = _load_module("test_fmi_a2", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    sha = fmi.canonical_body_sha256("SAME_BODY")

    # 1 Gmail message, 2 distinct Feishu message IDs with identical RFC & body
    rep = fmi.build_shadow_compare_report(
        shadow_items=[
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-1",
                "source_type": "sales-notes",
                "rfc_message_id": "dup-rfc@gs.com",
                "body_sha256": sha,
                "image_count": 0,
            },
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-2",
                "source_type": "sales-notes",
                "rfc_message_id": "dup-rfc@gs.com",
                "body_sha256": sha,
                "image_count": 0,
            },
        ],
        prod_items=[
            {
                "id": "g-1",
                "source_type": "sales-notes",
                "rfc_message_id": "dup-rfc@gs.com",
                "body_sha256": sha,
                "image_count": 0,
            }
        ],
        date_str="2026-12-01",
        period="AM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=_good_cov(1, 2),
        prod_coverage=_good_cov(1, 1),
        shift_succeeded=True,
        execution_id="exec-a2-rfc",
    )
    assert rep["matched_by_rfc"] == 1
    assert rep["prod_total"] == 1
    assert len(rep["feishu_only_messages"]) == 1
    assert rep["all_green"] is False
    assert "feishu_only_messages" in rep["all_green_reasons"]
    assert fmi.is_shadow_report_eligible_green(rep) is False

    # Pure extra Feishu message (unrelated RFC) also fails
    rep_extra = fmi.build_shadow_compare_report(
        shadow_items=[
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-extra",
                "source_type": "sales-notes",
                "rfc_message_id": "extra@gs.com",
                "body_sha256": sha,
                "image_count": 0,
            }
        ],
        prod_items=[],
        date_str="2026-12-01",
        period="AM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=_good_cov(1, 1),
        prod_coverage=_good_cov(1, 0),
        shift_succeeded=True,
        execution_id="exec-a2-extra",
    )
    assert rep_extra["all_green"] is False
    assert "feishu_only_messages" in rep_extra["all_green_reasons"]
    assert fmi.is_shadow_report_eligible_green(rep_extra) is False


def test_a3_empty_or_tokenless_has_more_marks_scan_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3 (minimal):
    - Non-strict pagination parsing is kept.
    - Empty response `{}` cannot prove scan completed -> `shadow_coverage_incomplete`.
    - `has_more=True` without a continuation `page_token` -> `shadow_coverage_incomplete`.
    - Normal empty `{"items": [], "has_more": False}` succeeds.
    """
    fmi = _load_module("test_fmi_a3", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_a3", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"]},
    }

    for bad_page in ({}, {"items": [], "has_more": True}, {"items": [], "has_more": True, "page_token": "  "}):
        proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        proxy.execution_id = "exec-a3-inc"
        proxy.list_messages.return_value = bad_page
        summary, report = cli._run_shadow_branch_safely(
            fmi=fmi,
            proxy=proxy,
            shadow_source="user_only",
            ingest_backend="shadow_compare_user_only",
            is_gmail_prod_shadow=True,
            shadow_failure_reason=None,
            config=cfg,
            date_str="2026-12-01",
            period="AM",
            prod_compare_items=[],
            prod_coverage=_good_cov(1, 0),
            execution_id="exec-a3-inc",
        )
        assert summary["ok"] is False
        assert summary["all_green"] is False
        assert "shadow_coverage_incomplete" in report["all_green_reasons"], (bad_page, report)

    ok_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    ok_proxy.execution_id = "exec-a3-ok"
    ok_proxy.list_messages.return_value = {"items": [], "has_more": False}
    ok_summary, ok_report = cli._run_shadow_branch_safely(
        fmi=fmi,
        proxy=ok_proxy,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        is_gmail_prod_shadow=True,
        shadow_failure_reason=None,
        config=cfg,
        date_str="2026-12-01",
        period="AM",
        prod_compare_items=[],
        prod_coverage=_good_cov(1, 0),
        execution_id="exec-a3-ok",
    )
    assert ok_summary["ok"] is True and ok_report["all_green"] is True


def test_a5_reconciliation_result_drives_shadow_failed_and_primary_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A5:
    - When reconciliation fails (even with zero read failures, e.g. `prod_coverage_missing`
      or `prod_only_messages`), CLI summary marks `ok=False` and sets `shadow_error` to the
      first failure reason while preserving all `all_green_reasons`.
    - Host `_record_shadow_shift_outcome` marks `ok=False`, `failed=True`, writes the first
      failure reason into `reason`, and preserves all `all_green_reasons`.
    """
    fmi = _load_module("test_fmi_a5", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_a5", CLI_SCRIPT)
    mdi = _load_module("test_mdi_a5", SCRIPTS_DIR / "market_digest_inputs.py")
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-a5"
    proxy.list_messages.return_value = {"items": [], "has_more": False}

    cfg_cli = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"]},
    }
    prod_item = {
        "id": "g-only",
        "source_type": "sales-notes",
        "rfc_message_id": "only@gs.com",
        "body_sha256": fmi.canonical_body_sha256("ONLY"),
        "image_count": 0,
    }
    # Both prod_coverage_missing AND prod_only_messages, with 0 read failures
    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config=cfg_cli,
        date_str="2026-12-01",
        period="AM",
        prod_compare_items=[prod_item],
        ingest_backend="shadow_compare_user_only",
        prod_coverage={},
        write_report=False,
        execution_id="exec-a5",
    )
    assert summary["all_green"] is False
    assert summary["ok"] is False
    assert summary["failed_reads"] == 0
    assert summary["prod_failed_reads"] == 0
    assert summary["all_green_reasons"] == ["prod_coverage_missing", "prod_only_messages"]
    assert summary["shadow_error"] == "prod_coverage_missing"

    # Host `_record_shadow_shift_outcome` reflects failed=True and reason=first reason
    prep_cfg = _make_prepare_config(mdi, tmp_path / "prep")
    mdi._mkdir(prep_cfg.state_root)
    shadow_state = mdi._record_shadow_shift_outcome(
        prep_cfg,
        prep_cfg.state_root,
        None,
        period="AM",
        exec_ident="exec-a5",
        mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        eff_shadow_failure=None,
        parsed_stdout={
            "ok": True,
            "shadow_compare": {
                **{k: v for k, v in summary.items() if k != "_report"},
                "report_written": True,
            },
        },
        child_timed_out=False,
        date_str="2026-12-01",
        persist_attempt=False,
    )
    assert shadow_state["ok"] is False
    assert shadow_state["all_green"] is False
    assert shadow_state["failed"] is True
    assert shadow_state["reason"] == "prod_coverage_missing"
    assert shadow_state["all_green_reasons"] == ["prod_coverage_missing", "prod_only_messages"]


def test_a6_probe_verifies_latest_verdict_by_execution_id_on_gate_reject_and_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A6:
    - Case 1 (green -> gate reject): First shadow run on `exec_id` is green; second run on same
      `exec_id` is rejected at entry gate (e.g. `snapshot_hash_mismatch`). Probe MUST break streak!
    - Case 2 (green -> overwrite write failure): First shadow run on `exec_id` is green; second run
      times out AND writing the failed shadow report onto disk fails (old green report remains on disk).
      Probe MUST still break streak by verifying the latest execution verdict!
    """
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_a6", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    mdi = _load_module("test_mdi_a6", SCRIPTS_DIR / "market_digest_inputs.py")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))

    hkt = _tz(timedelta(hours=8))
    date_str = "2026-12-01"
    now_hkt = datetime(2026, 12, 1, 9, 0, tzinfo=hkt)
    cfg = _make_prepare_config(mdi, tmp_path / "host")

    def _formal_runner(argv: list[str], **_kw: Any) -> Any:
        if "market_digest_cli.py" in argv[1]:
            snap = cfg.digest_output_dir / f"digest_{date_str}_AM.json"
            snap.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": date_str,
                        "period": "AM",
                        "count": 1,
                        "mail_fetch": _good_cov(1, 1),
                        "emails": [{"id": "g-a6", "from": "a@gs.com", "body": "B", "body_length": 1}],
                    }
                ),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": date_str,
                        "period": "AM",
                        "count": 1,
                        "output_file": str(snap),
                        "mail_fetch": _good_cov(1, 1),
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=96001,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": date_str, "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=96002,
            still_running=False,
        )

    exec_id = str(uuid.uuid4())
    prep = mdi.prepare_execution_inputs(
        cfg, "AM", exec_id, now=now_hkt, runner=_formal_runner, env_builder=lambda *a, **k: {}
    )
    assert prep["ok"] is True

    fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)
    s_desc = json.dumps({"execution_id": exec_id, "ingest_backend": "shadow_compare_user_only"}).encode("utf-8") + b"\n"

    def _green_shadow_runner(argv: list[str], **_kw: Any) -> Any:
        assert "shadow-compare" in argv
        rep = fmi.build_shadow_compare_report(
            shadow_items=[],
            prod_items=[],
            date_str=date_str,
            period="AM",
            ingest_backend="shadow_compare_user_only",
            shadow_coverage=_good_cov(1, 0),
            prod_coverage=_good_cov(1, 0),
            shift_succeeded=True,
            execution_id=exec_id,
        )
        fmi.write_shadow_compare_report(tmp_path, rep, shift_succeeded=True)
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "date": date_str,
                    "period": "AM",
                    "shadow_compare": {
                        "ok": True,
                        "all_green": True,
                        "all_green_reasons": [],
                        "report_written": True,
                        "failed_reads": 0,
                        "prod_failed_reads": 0,
                    },
                }
            ),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=96010,
            still_running=False,
        )

    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc)),
    ):
        res_green = mdi.run_shadow_compare_inputs(
            cfg,
            "AM",
            exec_id,
            now=now_hkt,
            runner=_green_shadow_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert res_green["ok"] is True
    assert res_green["shadow_compare"]["all_green"] is True
    assert fmi.count_consecutive_green_shadow_shifts(tmp_path, required=1)["ready_for_cutover"] is True
    assert not (cfg.state_root / "shadow_verdicts").exists()

    # --- Case 2: Rerun times out AND fallback report write fails (old green report stays on disk!) ---
    def _timeout_runner(argv: list[str], **_kw: Any) -> Any:
        _ = argv
        return mdi.ChildResult(
            returncode=None,
            stdout="",
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=True,
            pid=96011,
            still_running=False,
        )

    with (
        patch.object(
            mdi,
            "_start_mail_uds_proxy",
            create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc)),
        ),
        patch.object(
            mdi,
            "_ensure_failed_shadow_report_on_disk",
            create_autospec(
                mdi._ensure_failed_shadow_report_on_disk,
                return_value=(False, "shadow_report_write_failed:OSError"),
            ),
        ),
    ):
        res_write_fail = mdi.run_shadow_compare_inputs(
            cfg,
            "AM",
            exec_id,
            now=now_hkt,
            runner=_timeout_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert res_write_fail["shadow_compare"]["failed"] is True
    assert res_write_fail["shadow_compare"]["report_written"] is False
    # Old green report file is still physically on disk, yet probe MUST break streak!
    rep_path = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{date_str}_AM_{exec_id}.json"
    assert json.loads(rep_path.read_text(encoding="utf-8"))["all_green"] is True
    streak_after_wf = fmi.count_consecutive_green_shadow_shifts(tmp_path, required=1)
    assert streak_after_wf["consecutive_green"] == 0
    assert streak_after_wf["ready_for_cutover"] is False

    # Restore green verdict, then test Case 1: entry gate rejection (`snapshot_hash_mismatch`)!
    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc)),
    ):
        res_green2 = mdi.run_shadow_compare_inputs(
            cfg,
            "AM",
            exec_id,
            now=now_hkt,
            runner=_green_shadow_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert res_green2["shadow_compare"]["all_green"] is True
    assert fmi.count_consecutive_green_shadow_shifts(tmp_path, required=1)["ready_for_cutover"] is True

    # Tamper archived digest so entry gate rejects with `snapshot_hash_mismatch`
    archived = cfg.state_root / "batches" / "AM" / date_str / "digest_source.json"
    archived.write_text('{"tampered": true}\n', encoding="utf-8")
    # Even if fallback report overwrite is blocked, verdict MUST still break streak
    with patch.object(
        mdi,
        "_ensure_failed_shadow_report_on_disk",
        create_autospec(
            mdi._ensure_failed_shadow_report_on_disk,
            return_value=(False, "shadow_report_write_failed:OSError"),
        ),
    ):
        res_rej = mdi.run_shadow_compare_inputs(
            cfg,
            "AM",
            exec_id,
            now=now_hkt,
            runner=_green_shadow_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert res_rej["ok"] is False
    assert res_rej["code"] == "snapshot_hash_mismatch"
    streak_after_rej = fmi.count_consecutive_green_shadow_shifts(tmp_path, required=1)
    assert streak_after_rej["consecutive_green"] == 0
    assert streak_after_rej["ready_for_cutover"] is False

    # --- Case 3 (r2 A6): Rerun invalidates old green verdict ON START (before child returns),
    #     so even if BOTH report write AND end-of-run verdict write fail, old green stays invalidated!
    #     Also, if a report carries execution_id with NO verdict anywhere, probe rejects it. ---
    root2 = tmp_path / "a6_start_inv"
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(root2))
    cfg2 = _make_prepare_config(mdi, root2)
    date_str2 = "2026-12-01"
    exec_id2 = str(uuid.uuid4())

    def _formal_runner2(argv: list[str], **_kw: Any) -> Any:
        if "market_digest_cli.py" in argv[1]:
            snap = cfg2.digest_output_dir / f"digest_{date_str2}_AM.json"
            snap.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": date_str2,
                        "period": "AM",
                        "count": 1,
                        "mail_fetch": _good_cov(1, 1),
                        "emails": [{"id": "g-a6-2", "from": "a@gs.com", "body": "B", "body_length": 1}],
                    }
                ),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": date_str2,
                        "period": "AM",
                        "count": 1,
                        "output_file": str(snap),
                        "mail_fetch": _good_cov(1, 1),
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=96011,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": date_str2, "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=96012,
            still_running=False,
        )

    assert mdi.prepare_execution_inputs(
        cfg2, "AM", exec_id2, now=now_hkt, runner=_formal_runner2, env_builder=lambda *a, **k: {}
    )["ok"] is True
    s_desc2 = json.dumps({"execution_id": exec_id2, "ingest_backend": "shadow_compare_user_only"}).encode("utf-8") + b"\n"
    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc2)),
    ):
        def _green_runner_2(argv: list[str], **_kw: Any) -> Any:
            _ = argv
            rep = fmi.build_shadow_compare_report(
                shadow_items=[],
                prod_items=[],
                date_str=date_str2,
                period="AM",
                ingest_backend="shadow_compare_user_only",
                shadow_coverage=_good_cov(1, 0),
                prod_coverage=_good_cov(1, 0),
                shift_succeeded=True,
                execution_id=exec_id2,
            )
            fmi.write_shadow_compare_report(root2, rep, shift_succeeded=True)
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "shadow_compare": {
                            "ok": True,
                            "all_green": True,
                            "all_green_reasons": [],
                            "failed_reads": 0,
                            "prod_failed_reads": 0,
                            "report_written": True,
                        },
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=96013,
                still_running=False,
            )

        res_g2 = mdi.run_shadow_compare_inputs(
            cfg2, "AM", exec_id2, now=now_hkt, runner=_green_runner_2,
            env_builder=lambda *a, **k: {}, mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert res_g2["shadow_compare"]["all_green"] is True
    assert fmi.count_consecutive_green_shadow_shifts(root2, required=1)["ready_for_cutover"] is True

    # Simulate rerun where start writes "running", then runner crashes AND final verdict write fails!
    orig_record = mdi._record_shadow_execution_verdict
    call_n = {"n": 0}

    def _fail_after_start(*args: Any, **kwargs: Any) -> bool:
        call_n["n"] += 1
        if call_n["n"] == 1:
            return orig_record(*args, **kwargs)
        return False

    def _crash_runner(argv: list[str], **_kw: Any) -> Any:
        _ = argv
        # Mid-run check: old green verdict is ALREADY invalidated while child is running!
        mid_streak = fmi.count_consecutive_green_shadow_shifts(root2, required=1)
        assert mid_streak["ready_for_cutover"] is False
        raise OSError("simulated child crash")

    with (
        patch.object(mdi, "_start_mail_uds_proxy", create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc2))),
        patch.object(mdi, "_record_shadow_execution_verdict", create_autospec(mdi._record_shadow_execution_verdict, side_effect=_fail_after_start)),
        patch.object(mdi, "_ensure_failed_shadow_report_on_disk", create_autospec(mdi._ensure_failed_shadow_report_on_disk, return_value=(False, "write_fail"))),
    ):
        mdi.run_shadow_compare_inputs(
            cfg2, "AM", exec_id2, now=now_hkt, runner=_crash_runner,
            env_builder=lambda *a, **k: {}, mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    # Old green report is still on disk, final verdict write failed, yet start-invalidation blocks streak!
    after_crash = fmi.count_consecutive_green_shadow_shifts(root2, required=1)
    assert after_crash["ready_for_cutover"] is False
    assert after_crash["consecutive_green"] == 0

    # Missing verdict file with execution_id -> NOT eligible green (`shadow_verdict_missing`)!
    root_no_verdict = tmp_path / "a6_missing_verdict"
    rep_nv = fmi.build_shadow_compare_report(
        shadow_items=[], prod_items=[], date_str="2026-12-01", period="AM",
        ingest_backend="shadow_compare_user_only", shadow_coverage=_good_cov(1, 0),
        prod_coverage=_good_cov(1, 0), shift_succeeded=True, execution_id="exec-no-verdict",
    )
    fmi.write_shadow_compare_report(root_no_verdict, rep_nv, shift_succeeded=True)
    streak_nv = fmi.count_consecutive_green_shadow_shifts(root_no_verdict, required=1)
    assert streak_nv["ready_for_cutover"] is False
    assert "shadow_verdict_missing" in streak_nv["shifts"][-1]["reasons"]


def test_a6_single_authoritative_verdict_no_dual_write_false_green(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A6 (r3):
    - Host and probe share ONE authoritative verdict file under `data_root/state/mail-ingest/shadow_verdicts`.
    - No verdict is written under `state_root/shadow_verdicts`; a stray green verdict there cannot
      fool the probe when the authoritative `data_root` verdict is missing or non-green.
    - When the final green verdict write to `data_root` fails, host fails closed (`shadow_verdict_write_failed`)
      AND probe never counts the shift as green (verdict remains `running`).
    """
    import hashlib as _hl

    mdi = _load_module("test_mdi_a6_single", SCRIPTS_DIR / "market_digest_inputs.py")
    fmi = _load_module("test_fmi_a6_single", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    cfg = _make_prepare_config(mdi, tmp_path)
    now_hkt = datetime(2026, 12, 1, 9, 0, tzinfo=mdi.HKT)
    date_str = "2026-12-01"
    exec_id = str(uuid.uuid4())

    def _formal_runner(argv: list[str], **_kw: Any) -> Any:
        if "market_digest_cli.py" in argv[1]:
            snap = cfg.digest_output_dir / f"digest_{date_str}_AM.json"
            snap.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": date_str,
                        "period": "AM",
                        "count": 1,
                        "mail_fetch": _good_cov(1, 1),
                        "emails": [{"id": "g-a6-s", "from": "a@gs.com", "body": "B", "body_length": 1}],
                    }
                ),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": date_str,
                        "period": "AM",
                        "count": 1,
                        "output_file": str(snap),
                        "mail_fetch": _good_cov(1, 1),
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=96101,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": date_str, "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=96102,
            still_running=False,
        )

    assert mdi.prepare_execution_inputs(
        cfg, "AM", exec_id, now=now_hkt, runner=_formal_runner, env_builder=lambda *a, **k: {}
    )["ok"] is True

    uds_mod = _load_module("test_uds_a6_single", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    fake_uds = create_autospec(uds_mod.FeishuMailReadOnlyUdsProxy, instance=True)
    fake_uds.is_revoked = False
    fake_uds.stop.return_value = None
    s_desc = json.dumps({"execution_id": exec_id, "ingest_backend": "shadow_compare_user_only"}).encode("utf-8") + b"\n"

    def _green_shadow_runner(argv: list[str], **_kw: Any) -> Any:
        _ = argv
        rep = fmi.build_shadow_compare_report(
            shadow_items=[],
            prod_items=[],
            date_str=date_str,
            period="AM",
            ingest_backend="shadow_compare_user_only",
            shadow_coverage=_good_cov(1, 0),
            prod_coverage=_good_cov(1, 0),
            shift_succeeded=True,
            execution_id=exec_id,
        )
        fmi.write_shadow_compare_report(tmp_path, rep, shift_succeeded=True)
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "shadow_compare": {
                        "ok": True,
                        "all_green": True,
                        "all_green_reasons": [],
                        "report_written": True,
                        "failed_reads": 0,
                        "prod_failed_reads": 0,
                    },
                }
            ),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=96103,
            still_running=False,
        )

    # Simulate failure on final green verdict write (start "running" write succeeds, final "green" write fails)
    orig_write = fmi.write_shadow_execution_verdict

    def _fail_green_write(data_root: Path, **kwargs: Any) -> Path:
        if kwargs.get("verdict") == "green":
            raise OSError("disk full on authoritative verdict")
        return orig_write(data_root, **kwargs)

    with (
        patch.object(mdi, "_start_mail_uds_proxy", create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc))),
        patch.object(mdi, "_load_feishu_ingest_module", create_autospec(mdi._load_feishu_ingest_module, return_value=fmi)),
        patch.object(fmi, "write_shadow_execution_verdict", create_autospec(fmi.write_shadow_execution_verdict, side_effect=_fail_green_write)),
    ):
        res_fail = mdi.run_shadow_compare_inputs(
            cfg,
            "AM",
            exec_id,
            now=now_hkt,
            runner=_green_shadow_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert res_fail["shadow_compare"]["all_green"] is False
    assert res_fail["shadow_compare"]["reason"] == "shadow_verdict_write_failed"
    assert not (cfg.state_root / "shadow_verdicts").exists()

    # Even if a stray green verdict is planted under state_root, probe ONLY trusts data_root!
    rep_path = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{date_str}_AM_{exec_id}.json"
    fmi.write_shadow_execution_verdict_to_dir(
        cfg.state_root / "shadow_verdicts",
        execution_id=exec_id,
        verdict="green",
        ok=True,
        all_green=True,
        report_written=True,
        period="AM",
        date_str=date_str,
        ingest_backend="shadow_compare_user_only",
        report_sha256=_hl.sha256(rep_path.read_bytes()).hexdigest(),
    )
    streak = fmi.count_consecutive_green_shadow_shifts(tmp_path, required=1)
    assert streak["ready_for_cutover"] is False
    assert streak["consecutive_green"] == 0
    assert "shadow_run_in_progress" in streak["shifts"][-1]["reasons"]


@pytest.mark.asyncio
async def test_a7_rules_version_prevents_old_reports_from_completing_six_shifts(
    tmp_path: Path,
) -> None:
    """A7:
    - Reports carry `rules_version` (`SHADOW_COMPARE_RULES_VERSION`).
    - Probe counts ONLY green shifts produced by the current rules version;
      legacy green reports without `rules_version` (or older version) cannot complete 6 shifts.
    """
    fmi = _load_module("test_fmi_a7", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    probe = _load_module("test_probe_a7", PROBE_SCRIPT)
    from src.dalton.database import market_digest as md_db

    am_auto_id = str(uuid.uuid4())
    pm_auto_id = str(uuid.uuid4())
    schedules = [
        {"automation_id": am_auto_id, "period": "AM", "cron_expression": "30 8 * * 1-5", "timezone": "Asia/Shanghai"},
        {"automation_id": pm_auto_id, "period": "PM", "cron_expression": "0 17 * * 1-5", "timezone": "Asia/Shanghai"},
    ]
    as_of_utc = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
    shifts = [
        ("2026-11-26", "AM", "exec-v-1", am_auto_id, "2026-11-26T00:30:00+00:00"),
        ("2026-11-26", "PM", "exec-v-2", pm_auto_id, "2026-11-26T09:00:00+00:00"),
        ("2026-11-27", "AM", "exec-v-3", am_auto_id, "2026-11-27T00:30:00+00:00"),
        ("2026-11-27", "PM", "exec-v-4", pm_auto_id, "2026-11-27T09:00:00+00:00"),
        ("2026-11-30", "AM", "exec-v-5", am_auto_id, "2026-11-30T00:30:00+00:00"),
        ("2026-11-30", "PM", "exec-v-6", pm_auto_id, "2026-11-30T09:00:00+00:00"),
    ]
    outcomes = [
        {
            "date": d,
            "period": p,
            "execution_id": eid,
            "automation_id": aid,
            "scheduled_at": sched_at,
            "timezone": "Asia/Shanghai",
            "status": "completed",
        }
        for d, p, eid, aid, sched_at in shifts
    ]

    # Write 3 OLD green reports (missing rules_version) + 3 NEW green reports (current rules_version)
    for idx, (d, p, eid, _aid, _s) in enumerate(shifts):
        rep = fmi.build_shadow_compare_report(
            shadow_items=[],
            prod_items=[],
            date_str=d,
            period=p,
            ingest_backend="shadow_compare_user_only",
            shadow_coverage=_good_cov(1, 0),
            prod_coverage=_good_cov(1, 0),
            shift_succeeded=True,
            execution_id=eid,
        )
        assert rep["rules_version"] == fmi.SHADOW_COMPARE_RULES_VERSION
        if idx < 3:
            rep.pop("rules_version", None)
        rp = fmi.write_shadow_compare_report(tmp_path, rep, shift_succeeded=True)
        if idx >= 3:
            import hashlib as _hl

            fmi.write_shadow_execution_verdict(
                tmp_path,
                execution_id=eid,
                verdict="green",
                ok=True,
                all_green=True,
                report_written=True,
                period=p,
                date_str=d,
                ingest_backend="shadow_compare_user_only",
                report_sha256=_hl.sha256(rp.read_bytes()).hexdigest(),
            )

    @asynccontextmanager
    async def _noop_pool():
        yield

    with (
        patch.object(probe, "open_probe_db_pool", _noop_pool),
        patch.object(
            md_db,
            "load_market_digest_shift_schedules_and_outcomes",
            create_autospec(
                md_db.load_market_digest_shift_schedules_and_outcomes,
                return_value=(schedules, outcomes),
            ),
        ),
    ):
        code, payload = await probe.run_mail_shadow_streak_check(
            required=6,
            ingest_backend="shadow_compare_user_only",
            as_of=as_of_utc,
            research_home=tmp_path,
        )
    assert code == 2
    assert payload["ready_for_cutover"] is False
    assert payload["consecutive_green"] == 3
    assert payload["rules_version"] == fmi.SHADOW_COMPARE_RULES_VERSION


# ===========================================================================
# Group B: Feishu formal production mode data safety (B1-B3, B6)
# ===========================================================================


def test_b1_feishu_dedupe_committed_with_batch_id_and_inactive_until_snapshot_published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1:
    - Feishu dedupe rows MUST carry `batch_id` and be committed in the SAME SQLite transaction
      as `email_batch_commits`, taking effect ONLY AFTER the formal snapshot is published.
    - If a Feishu production batch exits before snapshot publish (either before batch commit
      or after batch commit before `os.replace`), switching to mixed mode
      `legacy_gws_plus_feishu_public` MUST NOT skip or relabel the matching Gmail email!
    """
    fmi = _load_module("test_fmi_b1", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b1", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "DIGEST_OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(cli, "DB_PATH", tmp_path / "vectors.db")
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)

    vec_conn = cli.init_feishu_db()
    out_file = tmp_path / "output" / "digest_2026-12-01_AM.json"
    rfc_id = "b1-unique-mail@gs.com"
    body_text = "B1 sellside research body"
    dkey, norm_rfc, body_sha = fmi.compute_mail_dedupe_key(rfc_id, body_text)
    mail_obj = {
        "id": "feishu:user:fm-b1",
        "from": "analyst@gs.com",
        "subject": "B1 Note",
        "date": "2026-12-01",
        "body": body_text,
        "rfc_message_id": norm_rfc,
        "dedupe_key": dkey,
        "body_sha256": body_sha,
        "source": "sales-notes",
        "is_priority": False,
        "research_eligible": True,
        "internal_date_ms": 1764550800000,
        "_mime_payload": {},
        "_feishu_attachments": [],
    }

    def _make_prod_res() -> dict[str, Any]:
        return {
            "emails": [dict(mail_obj)],
            "staged_items": [
                {
                    "mailbox_key": "user",
                    "feishu_message_id": "fm-b1",
                    "source_type": "sales-notes",
                    "mail": dict(mail_obj),
                    "staged_payload_path": None,
                    "summary": cli._build_email_summary_entry(mail_obj),
                    "internal_date_ms": mail_obj["internal_date_ms"],
                }
            ],
            "prior_emails": [],
            "prior_chunks": 0,
            "coverage": _good_cov(1, 1),
        }

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.ingest_backend = "feishu_user_only"
    proxy.mode = "user_only"
    proxy.run_mode = "production"
    proxy.check_epoch.return_value = None

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "embedding": {"model": "stub"},
    }

    # Case 1: Crash BEFORE batch commit (e.g. during stage publish) ->
    #         ZERO dedupe row may exist in ingested_mail_dedupe!
    def _fault_before_stage_publish(point: str) -> None:
        if point == "before_stage_publish":
            raise RuntimeError("crash_before_stage_publish")

    with (
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, return_value=[[0.1, 0.2]])),
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
        pytest.raises(RuntimeError, match="crash_before_stage_publish"),
    ):
        cli._commit_feishu_production_batch(
            _make_prod_res(),
            proxy=proxy,
            config=cfg,
            date_str="2026-12-01",
            period="AM",
            out_file=out_file,
            vec_conn=vec_conn,
            inject_fault_fn=_fault_before_stage_publish,
        )
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id=norm_rfc, body_sha256=body_sha) is None

    # Case 2: Crash AFTER batch commit tx BEFORE formal snapshot atomic replace (`os.replace`) ->
    #         dedupe row exists WITH `batch_id`, `snapshot_published` is False,
    #         AND `_filter_gmail_dedupe` in mixed mode MUST NOT skip or relabel Gmail!
    def _fault_before_replace(point: str) -> None:
        if point == "after_batch_commit_before_snapshot_replace":
            raise RuntimeError("crash_before_snapshot_replace")

    with (
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, return_value=[[0.1, 0.2]])),
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
        pytest.raises(RuntimeError, match="crash_before_snapshot_replace"),
    ):
        cli._commit_feishu_production_batch(
            _make_prod_res(),
            proxy=proxy,
            config=cfg,
            date_str="2026-12-01",
            period="AM",
            out_file=out_file,
            vec_conn=vec_conn,
            inject_fault_fn=_fault_before_replace,
        )

    hit = fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id=norm_rfc, body_sha256=body_sha)
    assert hit is not None
    assert hit["batch_id"] != "", "Feishu dedupe row MUST carry commit batch_id"
    b_rec = fmi.get_batch_commit(vec_conn, hit["batch_id"])
    assert b_rec is not None
    assert b_rec["snapshot_published"] is False

    # Even if candidate file were not passed in unpublished_batch_ids, unpublished batch MUST NOT
    # cause Gmail email to be skipped & relabeled!
    gmail_email = {
        "id": "gmail-b1",
        "from": "analyst@gs.com",
        "subject": "B1 Note",
        "body": body_text,
        "_mime_payload": {
            "payload": {"headers": [{"name": "Message-ID", "value": f"<{rfc_id}>"}]}
        },
    }
    kept, relabel_ids = cli._filter_gmail_dedupe([gmail_email], vec_conn, unpublished_batch_ids=())
    assert [e["id"] for e in kept] == ["gmail-b1"]
    assert relabel_ids == []

    # Case 3: Once formal snapshot IS published, dedupe takes effect!
    fmi.mark_batch_snapshot_published(vec_conn, hit["batch_id"], commit=True)
    kept2, relabel_ids2 = cli._filter_gmail_dedupe([gmail_email], vec_conn, unpublished_batch_ids=())
    assert kept2 == []
    assert relabel_ids2 == ["gmail-b1"]

    # Part 3 (r2 B1): Unpublished failed batch A must NOT permanently squat on a dedupe key;
    # successful retry batch B takes over the key in-place, and crash after replace before
    # `mark_batch_snapshot_published` (candidate gone) is healed on reading the verified formal file.
    dkey_take, rfc_take, sha_take = fmi.compute_mail_dedupe_key("takeover@gs.com", "Takeover body")
    fmi.record_ingested_dedupe(
        vec_conn, dedupe_key=dkey_take, gmail_email_id=None, rfc_message_id=rfc_take,
        body_sha256=sha_take, source_channel="feishu_user", source_msg_id="user:fm-take-a",
        batch_id="batch-failed-A", commit=False,
    )
    fmi.record_batch_commit(
        vec_conn, batch_id="batch-failed-A", ingest_backend="feishu_user_only",
        date_str="2026-12-01", period="AM", snapshot_published=False, commit=True,
    )
    # Retry batch B writes the same dedupe_key -> takes ownership from unpublished batch A!
    fmi.record_ingested_dedupe(
        vec_conn, dedupe_key=dkey_take, gmail_email_id=None, rfc_message_id=rfc_take,
        body_sha256=sha_take, source_channel="feishu_user", source_msg_id="user:fm-take-b",
        batch_id="batch-retry-B", commit=False,
    )
    fmi.record_batch_commit(
        vec_conn, batch_id="batch-retry-B", ingest_backend="feishu_user_only",
        date_str="2026-12-01", period="AM", snapshot_published=False, commit=True,
    )
    hit_take = fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id=rfc_take, body_sha256=sha_take)
    assert hit_take is not None and hit_take["batch_id"] == "batch-retry-B"
    # Simulate crash AFTER os.replace(cand, formal) and BEFORE mark_batch_snapshot_published (no candidate left!)
    healed_out = tmp_path / "output" / "digest_2026-12-02_AM.json"
    healed_out.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-12-02",
                "period": "AM",
                "emails": [{"id": "feishu:user:fm-take-b", "from": "a@gs.com", "body": "Takeover body"}],
                "mail_commit": {"batch_id": "batch-retry-B", "ingest_backend": "feishu_user_only"},
            }
        ),
        encoding="utf-8",
    )
    cli._load_committed_prior_snapshot(healed_out, vec_conn, expected_date="2026-12-02", expected_period="AM")
    assert fmi.get_batch_commit(vec_conn, "batch-retry-B")["snapshot_published"] is True
    assert fmi.is_dedupe_batch_published(vec_conn, "batch-retry-B") is True
    vec_conn.close()


def test_b1_cross_slot_backfill_prevents_gmail_duplicate_after_replace_before_mark(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 (r3, Codex high 2):
    If a prior shift (e.g. 2026-12-01 AM) crashes AFTER `os.replace` writes its formal snapshot
    and BEFORE `mark_batch_snapshot_published` (candidate is already gone), the NEXT shift
    (2026-12-01 PM or next day) switching to mixed mode MUST backfill `snapshot_published=1`
    from that prior formal snapshot before Gmail dedupe so the email is NOT re-ingested from Gmail.
    """
    fmi = _load_module("test_fmi_b1_cross", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b1_cross", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "DIGEST_OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(cli, "DB_PATH", tmp_path / "vectors.db")
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)

    vec_conn = cli.init_feishu_db()
    am_out = tmp_path / "output" / "digest_2026-12-01_AM.json"
    pm_out = tmp_path / "output" / "digest_2026-12-01_PM.json"
    rfc_id = "b1-cross-slot@gs.com"
    body_text = "Cross-slot Feishu AM research body"
    dkey, norm_rfc, body_sha = fmi.compute_mail_dedupe_key(rfc_id, body_text)
    mail_obj = {
        "id": "feishu:user:fm-cross-1",
        "from": "analyst@gs.com",
        "subject": "AM Note",
        "date": "2026-12-01",
        "body": body_text,
        "rfc_message_id": norm_rfc,
        "dedupe_key": dkey,
        "body_sha256": body_sha,
        "source": "sales-notes",
        "is_priority": False,
        "research_eligible": True,
        "internal_date_ms": 1764550800000,
        "_mime_payload": {},
        "_feishu_attachments": [],
    }
    prod_res = {
        "emails": [dict(mail_obj)],
        "staged_items": [
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-cross-1",
                "source_type": "sales-notes",
                "mail": dict(mail_obj),
                "staged_payload_path": None,
                "summary": cli._build_email_summary_entry(mail_obj),
                "internal_date_ms": mail_obj["internal_date_ms"],
            }
        ],
        "prior_emails": [],
        "prior_chunks": 0,
        "coverage": _good_cov(1, 1),
    }
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.ingest_backend = "feishu_user_only"
    proxy.mode = "user_only"
    proxy.run_mode = "production"
    proxy.check_epoch.return_value = None
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "embedding": {"model": "stub"},
    }

    # Crash right after os.replace(cand, am_out) BEFORE mark_batch_snapshot_published!
    with (
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, return_value=[[0.1, 0.2]])),
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
        patch.object(cli, "feishu_ingest_helpers", create_autospec(cli.feishu_ingest_helpers, return_value=fmi)),
        patch.object(fmi, "mark_batch_snapshot_published", create_autospec(fmi.mark_batch_snapshot_published, side_effect=RuntimeError("crash_before_mark_pub"))),
        pytest.raises(RuntimeError, match="crash_before_mark_pub"),
    ):
        cli._commit_feishu_production_batch(
            prod_res,
            proxy=proxy,
            config=cfg,
            date_str="2026-12-01",
            period="AM",
            out_file=am_out,
            vec_conn=vec_conn,
        )

    assert am_out.is_file()
    assert list((tmp_path / "output").glob(".digest_*.candidate.*.tmp")) == []
    am_bid = json.loads(am_out.read_text(encoding="utf-8"))["mail_commit"]["batch_id"]
    assert fmi.get_batch_commit(vec_conn, am_bid)["snapshot_published"] is False

    # Next shift (PM) runs in mixed mode: reads PM prior (empty), then runs Gmail dedupe
    cli._load_committed_prior_snapshot(pm_out, vec_conn, expected_date="2026-12-01", expected_period="PM")
    assert fmi.get_batch_commit(vec_conn, am_bid)["snapshot_published"] is True

    gmail_dup = {
        "id": "gmail-cross-1",
        "from": "analyst@gs.com",
        "subject": "AM Note",
        "body": body_text,
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": f"<{rfc_id}>"}]}},
    }
    kept, relabel_ids = cli._filter_gmail_dedupe([gmail_dup], vec_conn, unpublished_batch_ids=())
    assert kept == []
    assert relabel_ids == ["gmail-cross-1"]
    vec_conn.close()


def test_b1_feishu_in_progress_replay_skips_already_published_and_cleans_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 (r3, Codex high 3):
    If a Feishu batch publishes its formal snapshot and crashes BEFORE finalizing staging
    (either before or after `mark_batch_snapshot_published`), the next shift replaying
    `in_progress` ledger rows MUST detect that the formal snapshot already contains those emails,
    backfill dedupe/publish markers, mark ledger rows `committed`, remove staged payload/artifacts,
    and NOT re-ingest them into the next shift's snapshot.
    """
    fmi = _load_module("test_fmi_b1_replay", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b1_replay", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "DIGEST_OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(cli, "DB_PATH", tmp_path / "vectors.db")
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)

    vec_conn = cli.init_feishu_db()
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))

    # Case 1: Published batch (snapshot_published=True), crashed before _finalize_staged_feishu_messages
    dkey1, rfc1, sha1 = fmi.compute_mail_dedupe_key("replay-1@gs.com", "Replay body 1")
    mail1 = {
        "id": "feishu:user:fm-rep-1",
        "from": "analyst@gs.com",
        "subject": "Replay 1",
        "date": "2026-12-01",
        "body": "Replay body 1",
        "rfc_message_id": rfc1,
        "dedupe_key": dkey1,
        "body_sha256": sha1,
        "internal_date_ms": 1764550800000,
        "_mime_payload": {},
        "_feishu_attachments": [],
    }
    sp1 = fmi.write_staged_payload(tmp_path, "user", "fm-rep-1", mail1)
    fmi.write_staged_artifact(tmp_path, "user", "fm-rep-1", "snapshot_entry", {"summary": {"id": mail1["id"]}})
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="fm-rep-1",
        source_type="sales-notes",
        dedupe_key=dkey1,
        rfc_message_id=rfc1,
        internal_date_ms=mail1["internal_date_ms"],
        body_sha256=sha1,
        stage_mask=fmi.STAGE_ALL,
        staged_payload_path=sp1,
        status="in_progress",
        batch_id="2026-12-01_AM",
    )
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key=dkey1,
        gmail_email_id=None,
        rfc_message_id=rfc1,
        body_sha256=sha1,
        source_channel="feishu_user",
        source_msg_id="user:fm-rep-1",
        batch_id="2026-12-01_AM_b1",
        commit=False,
    )
    fmi.record_batch_commit(
        vec_conn,
        batch_id="2026-12-01_AM_b1",
        ingest_backend="feishu_user_only",
        date_str="2026-12-01",
        period="AM",
        snapshot_published=True,
        commit=True,
    )

    # Case 2: Formal AM snapshot already contains fm-rep-2, crashed BEFORE mark_batch_snapshot_published
    #         (and even before dedupe row existed) while ledger is still in_progress!
    dkey2, rfc2, sha2 = fmi.compute_mail_dedupe_key("replay-2@gs.com", "Replay body 2")
    mail2 = {
        "id": "feishu:user:fm-rep-2",
        "from": "analyst@gs.com",
        "subject": "Replay 2",
        "date": "2026-12-01",
        "body": "Replay body 2",
        "rfc_message_id": rfc2,
        "dedupe_key": dkey2,
        "body_sha256": sha2,
        "internal_date_ms": 1764550900000,
        "_mime_payload": {},
        "_feishu_attachments": [],
    }
    sp2 = fmi.write_staged_payload(tmp_path, "user", "fm-rep-2", mail2)
    fmi.write_staged_artifact(tmp_path, "user", "fm-rep-2", "snapshot_entry", {"summary": {"id": mail2["id"]}})
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="fm-rep-2",
        source_type="sales-notes",
        dedupe_key=dkey2,
        rfc_message_id=rfc2,
        internal_date_ms=mail2["internal_date_ms"],
        body_sha256=sha2,
        stage_mask=fmi.STAGE_ALL,
        staged_payload_path=sp2,
        status="in_progress",
        batch_id="2026-12-01_AM",
    )
    fmi.record_batch_commit(
        vec_conn,
        batch_id="2026-12-01_AM_b2",
        ingest_backend="feishu_user_only",
        date_str="2026-12-01",
        period="AM",
        snapshot_published=False,
        commit=True,
    )
    am_out = tmp_path / "output" / "digest_2026-12-01_AM.json"
    am_out.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-12-01",
                "period": "AM",
                "emails": [
                    {"id": "feishu:user:fm-rep-1", "from": "analyst@gs.com", "body": "Replay body 1"},
                    {"id": "feishu:user:fm-rep-2", "from": "analyst@gs.com", "body": "Replay body 2"},
                ],
                "mail_commit": {"batch_id": "2026-12-01_AM_b2", "ingest_backend": "feishu_user_only"},
            }
        ),
        encoding="utf-8",
    )

    pm_out = tmp_path / "output" / "digest_2026-12-01_PM.json"
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.ingest_backend = "feishu_user_only"
    proxy.mode = "user_only"
    proxy.run_mode = "production"
    proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "embedding": {"model": "stub"},
    }

    with patch.object(cli, "feishu_ingest_helpers", create_autospec(cli.feishu_ingest_helpers, return_value=fmi)):
        pm_res = cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user"],
            config=cfg,
            date_str="2026-12-01",
            period="PM",
            out_file=pm_out,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
            commit_batch=False,
        )

    # Neither already-published AM email may enter PM staged items/emails!
    assert pm_res["emails"] == []
    assert pm_res["staged_items"] == []
    # Both ledger rows are now committed and staging files/artifacts are cleaned up
    assert ledger.get_message("user", "fm-rep-1")["status"] == "committed"
    assert ledger.get_message("user", "fm-rep-2")["status"] == "committed"
    assert not Path(sp1).exists()
    assert not Path(sp2).exists()
    assert fmi.load_staged_artifact(tmp_path, "user", "fm-rep-1", "snapshot_entry") is None
    assert fmi.load_staged_artifact(tmp_path, "user", "fm-rep-2", "snapshot_entry") is None
    # Backfilled publish flag and dedupe row for Case 2
    assert fmi.get_batch_commit(vec_conn, "2026-12-01_AM_b2")["snapshot_published"] is True
    hit2 = fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id=rfc2, body_sha256=sha2)
    assert hit2 is not None
    assert fmi.is_dedupe_batch_published(vec_conn, hit2["batch_id"]) is True
    vec_conn.close()


def test_b2_cli_and_host_merge_missing_candidate_emails_before_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2 (r2):
    - Batch A (older commit) left candidate A with `{m1, m_only_a}`; Batch B (newer) formal has `{m1, m_only_b}`.
    - Both CLI and Host recovery MUST merge `m_only_a` into the formal snapshot atomically,
      mark batch A published, and THEN delete candidate A (no orphaned hidden candidate on disk).
    - Promoting newer candidate B over committed formal A that has unique emails also merges A's emails first.
    """
    fmi = _load_module("test_fmi_b2", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b2", CLI_SCRIPT)
    mdi = _load_module("test_mdi_b2", SCRIPTS_DIR / "market_digest_inputs.py")

    def _seed_scenario(root: Path) -> tuple[Path, Path, Path, sqlite3.Connection]:
        out_dir = root / "skills" / "market-digest" / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        vec_path = root / "skills" / "market-digest" / "vectors.db"
        vec_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(vec_path))
        fmi.ensure_batch_commit_table(conn)
        fmi.ensure_dedupe_table(conn)
        fmi.record_batch_commit(
            conn, batch_id="2026-12-01_AM_batchA", ingest_backend="feishu_user_only",
            date_str="2026-12-01", period="AM", snapshot_published=False, commit=True,
        )
        fmi.record_batch_commit(
            conn, batch_id="2026-12-01_AM_batchB", ingest_backend="feishu_user_only",
            date_str="2026-12-01", period="AM", snapshot_published=True, commit=True,
        )
        out_file = out_dir / "digest_2026-12-01_AM.json"
        out_file.write_text(
            json.dumps(
                {
                    "ok": True,
                    "status": "emails_fetched",
                    "date": "2026-12-01",
                    "period": "AM",
                    "count": 2,
                    "emails": [
                        {"id": "m1", "from": "a@gs.com", "subject": "S1", "date": "2026-12-01", "body": "B1"},
                        {"id": "m_only_b", "from": "b@gs.com", "subject": "SB", "date": "2026-12-01", "body": "BB"},
                    ],
                    "mail_commit": {"batch_id": "2026-12-01_AM_batchB", "ingest_backend": "feishu_user_only"},
                }
            ),
            encoding="utf-8",
        )
        cand_a = out_dir / ".digest_2026-12-01_AM.json.candidate.2026-12-01_AM_batchA.111.tmp"
        cand_a.write_text(
            json.dumps(
                {
                    "ok": True,
                    "status": "emails_fetched",
                    "date": "2026-12-01",
                    "period": "AM",
                    "count": 2,
                    "emails": [
                        {"id": "m1", "from": "a@gs.com", "subject": "S1", "date": "2026-12-01", "body": "B1"},
                        {"id": "m_only_a", "from": "a@gs.com", "subject": "SA", "date": "2026-12-01", "body": "BA"},
                    ],
                    "mail_commit": {"batch_id": "2026-12-01_AM_batchA", "ingest_backend": "feishu_user_only"},
                }
            ),
            encoding="utf-8",
        )
        return out_dir, out_file, cand_a, conn

    # 1. CLI: formal missing m_only_a -> merges m_only_a into formal AND cleans cand_a!
    cli_root_1 = tmp_path / "cli_merge"
    _od1, out1, cand1, conn1 = _seed_scenario(cli_root_1)
    monkeypatch.setattr(cli, "DATA_ROOT", cli_root_1)
    cli._promote_committed_candidates_for_file(
        out1, [cand1], conn1, expected_date="2026-12-01", expected_period="AM"
    )
    doc1 = json.loads(out1.read_text(encoding="utf-8"))
    assert {e["id"] for e in doc1["emails"]} == {"m1", "m_only_b", "m_only_a"}
    assert doc1["count"] == 3
    assert not cand1.exists()
    assert fmi.get_batch_commit(conn1, "2026-12-01_AM_batchA")["snapshot_published"] is True
    conn1.close()

    # 2. Host: formal missing m_only_a -> merges m_only_a into formal AND cleans cand_a!
    host_root_1 = tmp_path / "host_merge"
    _od3, out3, cand3, conn3 = _seed_scenario(host_root_1)
    conn3.close()
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(host_root_1))
    cfg_h1 = _make_prepare_config(mdi, host_root_1)
    assert mdi._recover_committed_candidate_for_date(cfg_h1, "2026-12-01", "AM") is True
    doc3 = json.loads(out3.read_text(encoding="utf-8"))
    assert {e["id"] for e in doc3["emails"]} == {"m1", "m_only_b", "m_only_a"}
    assert doc3["count"] == 3
    assert not cand3.exists()

    # 3. Promoting newer candidate B over formal A with unique email preserves A's email!
    cli_root_2 = tmp_path / "cli_promote_merge"
    od2 = cli_root_2 / "skills" / "market-digest" / "output"
    od2.mkdir(parents=True, exist_ok=True)
    conn2 = sqlite3.connect(str(cli_root_2 / "skills" / "market-digest" / "vectors.db"))
    fmi.ensure_batch_commit_table(conn2)
    fmi.record_batch_commit(conn2, batch_id="b-old", ingest_backend="feishu_user_only", date_str="2026-12-01", period="AM", snapshot_published=True, commit=True)
    fmi.record_batch_commit(conn2, batch_id="b-new", ingest_backend="feishu_user_only", date_str="2026-12-01", period="AM", snapshot_published=False, commit=True)
    out2 = od2 / "digest_2026-12-01_AM.json"
    out2.write_text(json.dumps({"ok": True, "status": "emails_fetched", "date": "2026-12-01", "period": "AM", "emails": [{"id": "old-only"}], "mail_commit": {"batch_id": "b-old"}}), encoding="utf-8")
    cand2 = od2 / ".digest_2026-12-01_AM.json.candidate.b-new.111.tmp"
    cand2.write_text(json.dumps({"ok": True, "status": "emails_fetched", "date": "2026-12-01", "period": "AM", "emails": [{"id": "new-only"}], "mail_commit": {"batch_id": "b-new"}}), encoding="utf-8")
    monkeypatch.setattr(cli, "DATA_ROOT", cli_root_2)
    cli._promote_committed_candidates_for_file(out2, [cand2], conn2, expected_date="2026-12-01", expected_period="AM")
    assert {e["id"] for e in json.loads(out2.read_text(encoding="utf-8"))["emails"]} == {"new-only", "old-only"}
    assert not cand2.exists()
    conn2.close()


@pytest.mark.asyncio
async def test_b3_render_single_lock_and_pending_remove_before_unlink_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3 (r2):
    1. Publish and remove share ONE lock and ONE `ver.json` under `_digest_fence_root()`
       (ZERO `.digest-lock` / `.digest-gen` files).
    2. If remove writes pending `intent.json` (`op="remove", state="pending"`) and crashes
       BEFORE `os.unlink(target)`, a subsequent stale writer completes the pending remove
       (unlinking `target` and committing `ver.json`) before raising `StaleDigestWriteError`,
       on both local and remote sandbox paths.
    """
    import shlex

    from src.dalton.conversations import render as render_mod
    from src.ptc_agent.agent.backends.sandbox import SandboxBackend

    fixed_fence = tmp_path / "b3_fence"
    stage_root = tmp_path / "b3_stage"
    ws_dir = tmp_path / "b3_ws"
    (ws_dir / "conversations").mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_FENCE_ROOT", str(fixed_fence))
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))
    monkeypatch.setattr(render_mod, "_DIGEST_TARGET_STAGE_DIR", None)

    async def _local_exec(cmd: str) -> SimpleNamespace:
        argv = shlex.split(cmd)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            *argv[1:],
            cwd=str(ws_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    be = create_autospec(SandboxBackend, instance=True)
    be.normalize_path.side_effect = lambda rel: rel if rel.startswith("/") else str(ws_dir / rel)
    be.aexecute.side_effect = _local_exec

    def _guard(ver: int, gen: int) -> Any:
        g = create_autospec(render_mod.DigestWriteGuard, instance=True)
        g.expected_version = ver
        g.writer_gen = gen
        g.verify_before_file_write.return_value = None
        return g

    rel_path = "conversations/2026-12-01.md"
    target_file = ws_dir / rel_path
    with (
        patch.object(render_mod, "bulk_upsert_files", create_autospec(render_mod.bulk_upsert_files, return_value=1)),
        patch.object(render_mod, "delete_file_rows", create_autospec(render_mod.delete_file_rows, return_value=1)),
    ):
        await render_mod.write_conversation_file_to_backend(
            "ws-b3", rel_path, "# B3_V1\n", backend=be, write_guard=_guard(1, 1), date_et="2026-12-01"
        )
        # Crash remove AFTER pending intent written, BEFORE os.unlink(target)!
        async def _crash_before_unlink(cmd: str) -> SimpleNamespace:
            _ = cmd
            return SimpleNamespace(exit_code=99, output="SIMULATED_CRASH_BEFORE_UNLINK\n")

        be_crash = create_autospec(SandboxBackend, instance=True)
        be_crash.normalize_path.side_effect = be.normalize_path.side_effect
        be_crash.aexecute.side_effect = _crash_before_unlink
        with pytest.raises(RuntimeError, match="exit_code=99"):
            await render_mod.remove_conversation_file_from_backend(
                "ws-b3", rel_path, backend=be_crash, write_guard=_guard(2, 2), date_et="2026-12-01"
            )
        # Target still exists because remove crashed before unlink, while pending remove intent is on disk!
        assert target_file.exists()

        # Stale writer (1, 1) arrives -> MUST complete pending remove (unlink target!) AND raise StaleDigestWriteError!
        with pytest.raises(render_mod.StaleDigestWriteError):
            await render_mod.write_conversation_file_to_backend(
                "ws-b3", rel_path, "# STALE_V1\n", backend=be, write_guard=_guard(1, 1), date_et="2026-12-01"
            )
        assert not target_file.exists(), "pending remove before unlink must be completed on stale writer"

        # Remote-sandbox script path: crash before unlink inside sandbox script -> stale writer completes pending remove!
        import base64 as _b64
        import hashlib as _hl
        import zlib as _zlib

        rel_remote = "conversations/2026-12-02.md"
        remote_target = ws_dir / rel_remote
        remote_target.write_text("# REMOTE_V1\n", encoding="utf-8")
        fdir, _lp, vp, ip = render_mod._local_fence_paths(os.path.realpath(str(remote_target)))
        render_mod._write_fence_intent_local(fdir, ip, 2, 2, "remove")
        stale_bytes = b"# STALE_REMOTE\n"
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            render_mod._SANDBOX_PUBLISH_INLINE_SCRIPT,
            str(remote_target),
            _b64.b64encode(_zlib.compress(stale_bytes)).decode("ascii"),
            _hl.sha256(stale_bytes).hexdigest(),
            "1",
            "1",
            str(fixed_fence),
            "",
            str(ws_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        assert proc.returncode == 42, (out_b + err_b).decode("utf-8", errors="replace")
        assert not remote_target.exists(), "remote sandbox script must finish pending remove on stale write"
        assert Path(vp).is_file() and json.loads(Path(vp).read_text(encoding="utf-8"))["op"] == "remove"

    # Strictly ONE lock & ONE ver.json under fixed_fence; ZERO .digest-lock / .digest-gen!
    assert list(fixed_fence.rglob("lock")) != []
    assert list(fixed_fence.rglob("ver.json")) != []
    assert list(stage_root.rglob(".digest-lock")) == [] if stage_root.exists() else True
    assert list(stage_root.rglob(".digest-gen")) == [] if stage_root.exists() else True


def test_b6_gmail_rollback_waits_for_live_feishu_pid_and_ignores_dead_pid(
    tmp_path: Path,
) -> None:
    """B6 (r2):
    - When switching back to Gmail while a Feishu production attempt has `still_running=True`
      and its PID is ALIVE, Gmail mode MUST NOT mutate that Feishu attempt AND MUST NOT start
      a parallel Gmail write against the same formal digest path (returns `digest_child_may_still_be_running`).
    - Once the Feishu PID is DEAD, Gmail mode ignores the incomplete Feishu attempt (still without
      mutating it) and starts a fresh Gmail attempt cleanly!
    """
    from datetime import timezone as _tz

    mdi = _load_module("test_mdi_b6", SCRIPTS_DIR / "market_digest_inputs.py")
    cfg = _make_prepare_config(mdi, tmp_path / "b6")
    mdi._mkdir(cfg.state_root)
    now_hkt = datetime(2026, 12, 1, 9, 0, tzinfo=_tz(timedelta(hours=8)))

    feishu_att = mdi._new_attempt(cfg, "AM", "2026-12-01", now_hkt)
    feishu_att["mail_production_source"] = "feishu_user_only"
    feishu_att["digest"]["spawned"] = True
    feishu_att["digest"]["still_running"] = True
    feishu_att["digest"]["pid"] = 999999
    mdi._persist(cfg.state_root, feishu_att)

    # 1. PID ALIVE -> Gmail mode refuses to start in parallel and does NOT mutate Feishu attempt!
    never_run = create_autospec(
        mdi.run_json_command,
        side_effect=AssertionError("Gmail runner must not run in parallel while Feishu PID is alive"),
    )
    with patch.object(mdi, "_pid_alive", create_autospec(mdi._pid_alive, return_value=True)):
        res_live = mdi.prepare_execution_inputs(
            cfg, "AM", str(uuid.uuid4()), now=now_hkt, runner=never_run, env_builder=lambda *a, **k: {},
        )
    assert res_live["ok"] is False
    assert res_live["usable"] is False
    assert res_live["reason"] == "digest_child_may_still_be_running"
    on_disk_live = mdi._load_state_json(
        mdi._attempt_path(cfg.state_root, "AM", "2026-12-01"), mdi.MAX_ATTEMPT_BYTES
    )
    assert on_disk_live is not None
    assert on_disk_live["phase"] == "digest_claimed"
    assert on_disk_live["digest"]["still_running"] is True

    # 2. PID DEAD -> Gmail mode ignores the incomplete Feishu attempt and runs fresh Gmail cleanly!
    def _gmail_runner(argv: list[str], **_kw: Any) -> Any:
        if "market_digest_cli.py" in argv[1]:
            snap = cfg.digest_output_dir / "digest_2026-12-01_AM.json"
            snap.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": "2026-12-01",
                        "period": "AM",
                        "mail_fetch": _good_cov(1, 1),
                        "emails": [{"id": "g-b6", "from": "a@gs.com", "body": "OK", "body_length": 2}],
                    }
                ),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": "2026-12-01",
                        "period": "AM",
                        "count": 1,
                        "output_file": str(snap),
                        "mail_fetch": _good_cov(1, 1),
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=96601,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": "2026-12-01", "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=96602,
            still_running=False,
        )

    with patch.object(mdi, "_pid_alive", create_autospec(mdi._pid_alive, return_value=False)):
        prep_res = mdi.prepare_execution_inputs(
            cfg, "AM", str(uuid.uuid4()), now=now_hkt, runner=_gmail_runner, env_builder=lambda *a, **k: {},
        )
    assert prep_res["ok"] is True and prep_res["usable"] is True


# ===========================================================================
# Lane 262: Shadow initial shift window & timeout progress preservation
# ===========================================================================


def test_shadow_initial_window_uses_shift_window_and_covers_formal_prod_emails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no prior shadow cursor exists:
    1. `_compute_shadow_initial_window_ms` prefers the actual start time (`started_unix`) of
       the most recent prior successful shift from `attempts/{AM,PM}/*.json`, and falls back
       to the fixed shift start (PM -> 08:00 HKT, AM -> prev day 18:00 HKT) when absent.
    2. `_extract_shadow_compare_from_formal_digest` attaches `internal_date_ms`.
    3. On the boundary page crossing `count_floor_ms`, a real sell-side domain email
       (`analyst@gs.com`) older than `count_floor_ms` that does NOT match any formal item is
       NOT counted as `feishu_only`, and once all formal items are matched scanning stops
       without fetching page 2.
    """
    import base64
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_l262_win", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_win", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    hkt = _tz(timedelta(hours=8))

    empty_state = tmp_path / "empty_inputs_state"
    empty_state.mkdir(parents=True, exist_ok=True)
    now_pm_ms = int(datetime(2026, 12, 4, 18, 30, tzinfo=hkt).timestamp() * 1000)
    expected_pm_start = int(datetime(2026, 12, 4, 8, 0, tzinfo=hkt).timestamp() * 1000)
    assert (
        cli._compute_shadow_initial_window_ms(
            date_str="2026-12-04",
            period="PM",
            prod_items=[],
            now_ms=now_pm_ms,
            fmi=fmi,
            inputs_state_root=empty_state,
        )
        == expected_pm_start
    )

    now_am_ms = int(datetime(2026, 12, 7, 8, 30, tzinfo=hkt).timestamp() * 1000)
    expected_am_start = int(datetime(2026, 12, 6, 18, 0, tzinfo=hkt).timestamp() * 1000)
    assert (
        cli._compute_shadow_initial_window_ms(
            date_str="2026-12-07",
            period="AM",
            prod_items=[],
            now_ms=now_am_ms,
            fmi=fmi,
            inputs_state_root=empty_state,
        )
        == expected_am_start
    )

    # Prior successful shift attempt overrides fixed fallback with its actual `started_unix`
    state_root = tmp_path / "inputs_state"
    (state_root / "attempts" / "PM").mkdir(parents=True, exist_ok=True)
    (state_root / "attempts" / "AM").mkdir(parents=True, exist_ok=True)
    fri_pm_started = datetime(2026, 12, 4, 21, 0, tzinfo=hkt).timestamp()
    mon_am_started = datetime(2026, 12, 7, 9, 0, tzinfo=hkt).timestamp()
    (state_root / "attempts" / "PM" / "2026-12-04.json").write_text(
        json.dumps({
            "schema": 1,
            "execution_id": "a" * 32,
            "period": "PM",
            "started_hkt_date": "2026-12-04",
            "authoritative_date": "2026-12-04",
            "started_unix": fri_pm_started,
            "phase": "complete",
            "result": {"ok": True},
        }),
        encoding="utf-8",
    )
    # Current shift's own attempt must be excluded!
    (state_root / "attempts" / "AM" / "2026-12-07.json").write_text(
        json.dumps({
            "schema": 1,
            "execution_id": "b" * 32,
            "period": "AM",
            "started_hkt_date": "2026-12-07",
            "authoritative_date": "2026-12-07",
            "started_unix": mon_am_started,
            "phase": "complete",
            "result": {"ok": True},
        }),
        encoding="utf-8",
    )
    assert (
        cli._compute_shadow_initial_window_ms(
            date_str="2026-12-07",
            period="AM",
            prod_items=[],
            now_ms=now_am_ms,
            fmi=fmi,
            inputs_state_root=state_root,
        )
        == int(fri_pm_started * 1000)
    )

    # Formal digest extraction attaches internal_date_ms from Gmail internalDate
    sat_mail_ms = int(datetime(2026, 12, 5, 14, 0, tzinfo=hkt).timestamp() * 1000)
    gmail_msg = {
        "id": "g-ext-1",
        "internalDate": str(sat_mail_ms),
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "analyst@gs.com"},
                {"name": "Message-ID", "value": "<ext-1@gs.com>"},
            ],
            "body": {"data": base64.urlsafe_b64encode(b"NOTE_BODY").decode("ascii")},
        },
    }
    fetcher = create_autospec(cli._fetch_gmail_message_full_readonly, return_value=gmail_msg)
    extracted, _cov, err = cli._extract_shadow_compare_from_formal_digest(
        {
            "date": "2026-12-07",
            "period": "AM",
            "mail_fetch": _good_cov(1, 1),
            "emails": [{"id": "g-ext-1", "source": "sales-notes", "body": "NOTE_BODY", "body_length": 9}],
        },
        data_root=tmp_path,
        fetch_gmail_message_fn=fetcher,
    )
    assert err is None and extracted is not None
    assert extracted[0]["internal_date_ms"] == sat_mail_ms

    # End-to-end `_run_feishu_shadow_mailboxes` with REAL sell-side domain (`analyst@gs.com`)
    # on the boundary page:
    # - `fm-in` (22:00 HKT >= 21:00 HKT count_floor_ms) matches formal prod item.
    # - `fm-prev-sales` (19:30 HKT < 21:00 HKT count_floor_ms) is a real sell-side gs.com email
    #   already consumed by Friday PM -> MUST NOT be counted as `feishu_only`!
    # - All formal items matched + floor reached -> MUST stop after page 1 and NOT fetch page 2.
    in_win_ms = int(datetime(2026, 12, 4, 22, 0, tzinfo=hkt).timestamp() * 1000)
    prev_shift_sales_ms = int(datetime(2026, 12, 4, 19, 30, tzinfo=hkt).timestamp() * 1000)
    eml_sales_cur = (
        b"From: analyst@gs.com\r\nSubject: Cur Note\r\nMessage-ID: <cur-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nCUR_BODY"
    )
    eml_sales_prev = (
        b"From: analyst@gs.com\r\nSubject: Prior Shift Note\r\nMessage-ID: <prev-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nPREV_SHIFT_BODY"
    )
    listed_tokens: list[str | None] = []

    def _list_pages(mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (mb, folder_id, page_size)
        listed_tokens.append(page_token)
        if page_token is None:
            return {"items": ["fm-in", "fm-prev-sales"], "has_more": True, "page_token": "tok-page-2"}
        raise AssertionError("Shadow scan must stop at count floor once all formal items are matched")

    def _get_msg(mb: str, mid: str) -> dict[str, Any]:
        _ = mb
        if mid == "fm-in":
            return {
                "message_id": mid,
                "internal_date": str(in_win_ms),
                "raw": base64.urlsafe_b64encode(eml_sales_cur).decode("ascii"),
            }
        return {
            "message_id": mid,
            "internal_date": str(prev_shift_sales_ms),
            "raw": base64.urlsafe_b64encode(eml_sales_prev).decode("ascii"),
        }

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-l262-win"
    proxy._deadline_monotonic = None
    proxy.list_messages.side_effect = _list_pages
    proxy.get_message.side_effect = _get_msg

    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config={
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "feishu_mail": {"user_folders": ["INBOX"]},
        },
        date_str="2026-12-07",
        period="AM",
        prod_compare_items=[
            {
                "id": "g-cur-1",
                "source_type": "sales-notes",
                "rfc_message_id": "cur-1@gs.com",
                "body_sha256": fmi.canonical_body_sha256("CUR_BODY"),
                "image_count": 0,
                "internal_date_ms": in_win_ms,
            }
        ],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=False,
        execution_id="exec-l262-win",
        inputs_state_root=state_root,
    )
    assert listed_tokens == [None]
    assert summary["all_green"] is True
    assert summary["matched_by_rfc"] == 1
    assert summary["feishu_only_count"] == 0
    assert summary["_report"]["shadow_coverage"]["pages"] == 1
    assert summary["_report"]["shadow_coverage"]["listed"] == 2


def test_shadow_timeout_report_preserves_real_progress_and_keeps_all_green_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When shadow scan hits `shadow_scan_timeout` mid-scan:
    - Timeout report records actual `pages`, `listed`, `failed_reads`, and per-mailbox counts
      rather than hardcoded `0 / 0 / 1`.
    - `all_green` remains `False`, `shadow_failed` is `True`, `shadow_scan_complete` is `False`,
      and `shadow_error` is `"shadow_scan_timeout"`.
    """
    import base64
    from datetime import timezone as _tz
    import time as _time

    fmi = _load_module("test_fmi_l262_to", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_to", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    hkt = _tz(timedelta(hours=8))
    msg_ts = int(datetime(2026, 12, 4, 15, 0, tzinfo=hkt).timestamp() * 1000)
    eml_ok = (
        b"From: analyst@gs.com\r\nSubject: OK\r\nMessage-ID: <ok-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nOK_BODY"
    )

    # Case 1: 0 failed_reads, user mailbox finishes 1 page (2 msgs), public mailbox times out
    # on page 1 after listing its 1st message -> total pages=2, listed=3, failed_reads=0.
    proxy_zero = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_zero.execution_id = "exec-l262-to-0"
    proxy_zero._deadline_monotonic = None

    def _list_zero(mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (folder_id, page_size, page_token)
        if mb == "user":
            return {"items": ["u1", "u2"], "has_more": False, "page_token": ""}
        return {"items": ["p1", "p2"], "has_more": True, "page_token": "pub-p2"}

    def _get_zero(mb: str, mid: str) -> dict[str, Any]:
        if mb == "public" and mid == "p1":
            _time.sleep(0.06)
        return {
            "message_id": mid,
            "internal_date": str(msg_ts),
            "raw": base64.urlsafe_b64encode(eml_ok).decode("ascii"),
        }

    proxy_zero.list_messages.side_effect = _list_zero
    proxy_zero.get_message.side_effect = _get_zero
    cfg_to = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {
            "user_folders": ["INBOX"],
            "public_folders": ["INBOX"],
            "shadow_scan_timeout_seconds": 0.04,
        },
    }
    sum_zero, rep_zero = cli._run_shadow_branch_safely(
        fmi=fmi,
        proxy=proxy_zero,
        shadow_source="dual_feishu",
        ingest_backend="shadow_compare",
        is_gmail_prod_shadow=True,
        shadow_failure_reason=None,
        config=cfg_to,
        date_str="2026-12-04",
        period="PM",
        prod_compare_items=[],
        prod_coverage=_good_cov(1, 0),
        execution_id="exec-l262-to-0",
    )
    assert sum_zero["ok"] is False
    assert sum_zero["all_green"] is False
    assert sum_zero["shadow_error"] == "shadow_scan_timeout"
    assert sum_zero["failed_reads"] == 0
    assert rep_zero["all_green"] is False
    assert rep_zero["shadow_failed"] is True
    assert rep_zero["shadow_scan_complete"] is False
    assert rep_zero["shadow_error"] == "shadow_scan_timeout"
    assert "shadow_scan_timeout" in rep_zero["all_green_reasons"]
    assert rep_zero["failed_reads"] == 0
    assert rep_zero["shadow_coverage"]["pages"] == 2
    assert rep_zero["shadow_coverage"]["listed"] == 3
    assert rep_zero["shadow_coverage"]["failed_reads"] == 0
    assert rep_zero["shadow_coverage"]["more_unfetched"] is True
    assert rep_zero["shadow_coverage"]["mailboxes"]["user"] == {
        "pages": 1,
        "listed": 2,
        "more_unfetched": False,
    }
    assert rep_zero["shadow_coverage"]["mailboxes"]["public"] == {
        "pages": 1,
        "listed": 1,
        "more_unfetched": True,
    }

    # Case 2: 2 RetryableMessageErrors before timeout on page 2 -> pages=2, listed=3, failed_reads=2.
    proxy_errs = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_errs.execution_id = "exec-l262-to-2"
    proxy_errs._deadline_monotonic = None

    def _list_errs(mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (mb, folder_id, page_size)
        if page_token is None:
            return {"items": ["e1", "e2"], "has_more": True, "page_token": "p2"}
        return {"items": ["e3"], "has_more": False, "page_token": ""}

    def _get_errs(mb: str, mid: str) -> dict[str, Any]:
        _ = mb
        if mid in ("e1", "e2"):
            return {"message_id": mid, "internal_date": "", "raw": ""}  # -> RetryableMessageError
        _time.sleep(0.06)
        return {
            "message_id": mid,
            "internal_date": str(msg_ts),
            "raw": base64.urlsafe_b64encode(eml_ok).decode("ascii"),
        }

    proxy_errs.list_messages.side_effect = _list_errs
    proxy_errs.get_message.side_effect = _get_errs
    sum_errs, rep_errs = cli._run_shadow_branch_safely(
        fmi=fmi,
        proxy=proxy_errs,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        is_gmail_prod_shadow=True,
        shadow_failure_reason=None,
        config=cfg_to,
        date_str="2026-12-04",
        period="PM",
        prod_compare_items=[],
        prod_coverage=_good_cov(1, 0),
        execution_id="exec-l262-to-2",
    )
    assert sum_errs["all_green"] is False
    assert sum_errs["failed_reads"] == 2
    assert rep_errs["all_green"] is False
    assert rep_errs["shadow_error"] == "shadow_scan_timeout"
    assert rep_errs["failed_reads"] == 2
    assert rep_errs["shadow_coverage"]["pages"] == 2
    assert rep_errs["shadow_coverage"]["listed"] == 3
    assert rep_errs["shadow_coverage"]["failed_reads"] == 2
    assert rep_errs["shadow_coverage"]["more_unfetched"] is True


def test_shadow_r2_monday_empty_shift_catches_saturday_feishu_only_sales_mail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Monday AM empty shift (`prod_compare_items=[]`) uses Friday PM's actual `started_unix`
    as `count_floor_ms`, so a Saturday Feishu-only sell-side email (`analyst@gs.com`) is
    captured in `feishu_only_messages` and fails `all_green` instead of false-green.
    """
    import base64
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_l262_r2_mon", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_r2_mon", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    hkt = _tz(timedelta(hours=8))

    state_root = tmp_path / "inputs_mon"
    (state_root / "attempts" / "PM").mkdir(parents=True, exist_ok=True)
    fri_pm_started = datetime(2026, 12, 4, 21, 0, tzinfo=hkt).timestamp()
    (state_root / "attempts" / "PM" / "2026-12-04.json").write_text(
        json.dumps({
            "schema": 1,
            "execution_id": "1" * 32,
            "period": "PM",
            "started_hkt_date": "2026-12-04",
            "authoritative_date": "2026-12-04",
            "started_unix": fri_pm_started,
            "phase": "complete",
            "result": {"ok": True},
        }),
        encoding="utf-8",
    )

    sat_ms = int(datetime(2026, 12, 5, 14, 0, tzinfo=hkt).timestamp() * 1000)
    fri_before_ms = int(datetime(2026, 12, 4, 19, 0, tzinfo=hkt).timestamp() * 1000)
    eml_sat = (
        b"From: analyst@gs.com\r\nSubject: Sat Note\r\nMessage-ID: <sat-only@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nSAT_BODY"
    )
    eml_fri = (
        b"From: analyst@gs.com\r\nSubject: Fri Consumed\r\nMessage-ID: <fri-old@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nFRI_BODY"
    )
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-r2-mon-empty"
    proxy._deadline_monotonic = None
    proxy.list_messages.return_value = {"items": ["fm-sat", "fm-fri"], "has_more": False, "page_token": ""}

    def _get_msg(_mb: str, mid: str) -> dict[str, Any]:
        if mid == "fm-sat":
            return {
                "message_id": mid,
                "internal_date": str(sat_ms),
                "raw": base64.urlsafe_b64encode(eml_sat).decode("ascii"),
            }
        return {
            "message_id": mid,
            "internal_date": str(fri_before_ms),
            "raw": base64.urlsafe_b64encode(eml_fri).decode("ascii"),
        }

    proxy.get_message.side_effect = _get_msg

    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config={
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "feishu_mail": {"user_folders": ["INBOX"]},
        },
        date_str="2026-12-07",
        period="AM",
        prod_compare_items=[],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 0),
        write_report=False,
        execution_id="exec-r2-mon-empty",
        inputs_state_root=state_root,
    )
    assert summary["all_green"] is False
    assert summary["ok"] is False
    assert summary["feishu_only_count"] == 1
    assert "feishu_only_messages" in summary["all_green_reasons"]
    # Only the Saturday email (>= Friday 21:00 HKT) is counted; Friday 19:00 HKT is excluded!
    feishu_only_ids = [m["feishu_message_id"] for m in summary["_report"]["feishu_only_messages"]]
    assert feishu_only_ids == ["fm-sat"]


def test_shadow_r2_feishu_5h_earlier_matches_past_floor_and_excludes_prior_shift_sales_mail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Feishu received a formal email 5 hours earlier than Gmail (older than `count_floor_ms`):
    - Scanning continues past `count_floor_ms` into page 2 while formal items remain unmatched.
    - Real sell-side emails (`analyst@gs.com`) older than `count_floor_ms` that were already
      processed by the previous shift are NOT counted as `feishu_only`.
    - Once the 5h-earlier email matches, scanning stops immediately without fetching page 3.
    """
    import base64
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_l262_r2_5h", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_r2_5h", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    hkt = _tz(timedelta(hours=8))

    state_root = tmp_path / "inputs_5h"
    (state_root / "attempts" / "PM").mkdir(parents=True, exist_ok=True)
    prev_pm_started = datetime(2026, 12, 4, 21, 0, tzinfo=hkt).timestamp()
    (state_root / "attempts" / "PM" / "2026-12-04.json").write_text(
        json.dumps({
            "schema": 1,
            "execution_id": "2" * 32,
            "period": "PM",
            "started_hkt_date": "2026-12-04",
            "authoritative_date": "2026-12-04",
            "started_unix": prev_pm_started,
            "phase": "complete",
            "result": {"ok": True},
        }),
        encoding="utf-8",
    )

    gmail_ts_ms = int(datetime(2026, 12, 4, 22, 0, tzinfo=hkt).timestamp() * 1000)
    feishu_early_ms = gmail_ts_ms - 5 * 3600 * 1000  # 17:00 HKT (< 21:00 HKT count_floor_ms)
    prior_consumed_ms = int(datetime(2026, 12, 4, 19, 30, tzinfo=hkt).timestamp() * 1000)
    eml_prior = (
        b"From: analyst@gs.com\r\nSubject: Prior Consumed\r\nMessage-ID: <prior-shift@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nPRIOR_CONSUMED"
    )
    eml_early = (
        b"From: analyst@gs.com\r\nSubject: Early Feishu\r\nMessage-ID: <early-5h@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nEARLY_5H_BODY"
    )
    seen_tokens: list[str | None] = []

    def _list_pages(_mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (folder_id, page_size)
        seen_tokens.append(page_token)
        if page_token is None:
            return {"items": ["fm-prior-p1"], "has_more": True, "page_token": "tok-p2"}
        if page_token == "tok-p2":
            return {"items": ["fm-early-p2"], "has_more": True, "page_token": "tok-p3"}
        raise AssertionError("Must stop after all formal emails are matched without fetching page 3")

    def _get_msg(_mb: str, mid: str) -> dict[str, Any]:
        if mid == "fm-prior-p1":
            return {
                "message_id": mid,
                "internal_date": str(prior_consumed_ms),
                "raw": base64.urlsafe_b64encode(eml_prior).decode("ascii"),
            }
        return {
            "message_id": mid,
            "internal_date": str(feishu_early_ms),
            "raw": base64.urlsafe_b64encode(eml_early).decode("ascii"),
        }

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-r2-5h"
    proxy._deadline_monotonic = None
    proxy.list_messages.side_effect = _list_pages
    proxy.get_message.side_effect = _get_msg

    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config={
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "feishu_mail": {"user_folders": ["INBOX"]},
        },
        date_str="2026-12-05",
        period="AM",
        prod_compare_items=[
            {
                "id": "g-early-5h",
                "source_type": "sales-notes",
                "rfc_message_id": "early-5h@gs.com",
                "body_sha256": fmi.canonical_body_sha256("EARLY_5H_BODY"),
                "image_count": 0,
                "internal_date_ms": gmail_ts_ms,
            }
        ],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=False,
        execution_id="exec-r2-5h",
        inputs_state_root=state_root,
    )
    assert seen_tokens == [None, "tok-p2"]
    assert summary["all_green"] is True
    assert summary["matched_by_rfc"] == 1
    assert summary["feishu_only_count"] == 0
    assert summary["prod_only_count"] == 0
    assert summary["shadow_scan_complete"] is True


def test_shadow_r2_budget_exhausted_with_unmatched_prod_marks_coverage_incomplete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When page budget runs out while formal emails remain unmatched past `count_floor_ms`,
    coverage MUST be marked incomplete (`more_unfetched=True`, `shadow_scan_complete=False`,
    `all_green=False` with `shadow_coverage_incomplete`).
    """
    import base64
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_l262_r2_bud", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_r2_bud", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    hkt = _tz(timedelta(hours=8))

    old_ms = int(datetime(2026, 12, 4, 5, 0, tzinfo=hkt).timestamp() * 1000)
    eml_prior = (
        b"From: analyst@gs.com\r\nSubject: Old Sales\r\nMessage-ID: <old-sales@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nOLD_SALES"
    )

    def _list_pages(_mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (folder_id, page_size)
        if page_token is None:
            return {"items": ["fm-p1"], "has_more": True, "page_token": "tok-p2"}
        if page_token == "tok-p2":
            return {"items": ["fm-p2"], "has_more": True, "page_token": "tok-p3"}
        return {"items": ["fm-p3"], "has_more": False, "page_token": ""}

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-r2-budget"
    proxy._deadline_monotonic = None
    proxy.list_messages.side_effect = _list_pages
    proxy.get_message.side_effect = lambda _mb, mid: {
        "message_id": mid,
        "internal_date": str(old_ms),
        "raw": base64.urlsafe_b64encode(eml_prior).decode("ascii"),
    }

    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config={
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "feishu_mail": {
                "user_folders": ["INBOX"],
                "max_top_pages": 1,
                "max_backfill_pages": 1,
            },
        },
        date_str="2026-12-04",
        period="PM",
        prod_compare_items=[
            {
                "id": "g-unmatched",
                "source_type": "sales-notes",
                "rfc_message_id": "never-found@gs.com",
                "body_sha256": fmi.canonical_body_sha256("NEVER_FOUND"),
                "image_count": 0,
            }
        ],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=False,
        execution_id="exec-r2-budget",
    )
    assert summary["all_green"] is False
    assert summary["shadow_scan_complete"] is False
    assert summary["more_unfetched"] is True
    assert "shadow_coverage_incomplete" in summary["all_green_reasons"]
    assert summary["feishu_only_count"] == 0
    assert summary["_report"]["shadow_coverage"]["pages"] == 2
    assert summary["_report"]["shadow_coverage"]["more_unfetched"] is True


def test_shadow_r2_sqlite_ledger_cold_start_timeout_does_not_persist_cursor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a cold-start SQLite shadow ledger (`FeishuLedger`), timing out during Case A MUST NOT
    pre-write a cursor row, so the next shift does not mistake an aborted cold start for
    restorable progress.
    """
    import time as _time

    fmi = _load_module("test_fmi_l262_r2_sql", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    ledger = fmi.FeishuLedger(tmp_path / "feishu_shadow_ledger.sqlite")
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.list_messages.return_value = {"items": ["m1", "m2"], "has_more": True, "page_token": "p2"}

    def _slow_mid(_mid: str) -> int | None:
        _time.sleep(0.05)
        return int(datetime(2026, 12, 4, 10, 0, tzinfo=UTC).timestamp() * 1000)

    with pytest.raises(fmi.ShadowScanTimeoutError) as exc_info:
        fmi.scan_mailbox_folder(
            proxy=proxy,
            ledger=ledger,
            mailbox_key="public",
            folder_id="INBOX",
            initial_watermark_ms=int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp() * 1000),
            initial_floor_ms=int(datetime(2026, 12, 4, 8, 0, tzinfo=UTC).timestamp() * 1000),
            on_message_id=_slow_mid,
            deadline_monotonic=_time.monotonic() + 0.02,
        )
    assert exc_info.value.progress is not None
    assert exc_info.value.progress["pages"] == 1
    assert exc_info.value.progress["listed"] == 1
    # No premature cursor persisted on SQLite cold-start timeout!
    assert ledger.get_cursor("public", "INBOX") is None


def test_shadow_r2_epoch_check_timeout_and_host_timeout_alignment_and_fallback_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify remaining timeout paths preserve real progress and host timeout aligns with config.json:
    1. `_finalize_shadow_compare_after_gmail`: when scan succeeded (pages=1, listed=1) and
       `proxy.check_epoch()` raises `ShadowScanTimeoutError`, the written report keeps real
       `pages=1, listed=1, failed_reads=0` while marking `all_green=False`.
    2. `_shadow_subprocess_timeout_seconds(config)`: reads `feishu_mail.shadow_scan_timeout_seconds`
       from `config.json` and returns `val + 15.0` (e.g. 480 -> 495.0).
    3. Host `_ensure_failed_shadow_report_on_disk` preserves partial progress from a report
       written by THIS child run before the host subprocess timeout fired.
    """
    import base64
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_l262_r2_ep", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_r2_ep", CLI_SCRIPT)
    mdi = _load_module("test_mdi_l262_r2_ep", SCRIPTS_DIR / "market_digest_inputs.py")
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.delenv("MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS", raising=False)
    hkt = _tz(timedelta(hours=8))

    # 1. Final check_epoch() timeout preserves scanned pages=1, listed=1, failed_reads=0
    msg_ts = int(datetime(2026, 12, 4, 15, 0, tzinfo=hkt).timestamp() * 1000)
    eml_ok = (
        b"From: analyst@gs.com\r\nSubject: OK\r\nMessage-ID: <ep-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nEP_BODY"
    )
    proxy_ep = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_ep.execution_id = "exec-r2-epoch-to"
    proxy_ep._deadline_monotonic = None
    proxy_ep.list_messages.return_value = {"items": ["fm-ep-1"], "has_more": False, "page_token": ""}
    proxy_ep.get_message.return_value = {
        "message_id": "fm-ep-1",
        "internal_date": str(msg_ts),
        "raw": base64.urlsafe_b64encode(eml_ok).decode("ascii"),
    }
    proxy_ep.check_epoch.side_effect = fmi.ShadowScanTimeoutError("shadow_scan_timeout")

    summary_ep = cli._finalize_shadow_compare_after_gmail(
        fmi=fmi,
        proxy=proxy_ep,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        shadow_failure_reason=None,
        config={"email_sources": {"domains": ["gs.com"], "priority_senders": []}, "feishu_mail": {"user_folders": ["INBOX"]}},
        date_str="2026-12-04",
        period="PM",
        prod_compare_items=[
            {
                "id": "g-ep-1",
                "source_type": "sales-notes",
                "rfc_message_id": "ep-1@gs.com",
                "body_sha256": fmi.canonical_body_sha256("EP_BODY"),
                "image_count": 0,
                "internal_date_ms": msg_ts,
            }
        ],
        prod_coverage=_good_cov(1, 1),
        execution_id="exec-r2-epoch-to",
    )
    assert summary_ep["ok"] is False
    assert summary_ep["all_green"] is False
    assert summary_ep["shadow_error"] == "shadow_scan_timeout"
    rep_ep_path = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / "shadow_2026-12-04_PM_exec-r2-epoch-to.json"
    rep_ep = json.loads(rep_ep_path.read_text(encoding="utf-8"))
    assert rep_ep["all_green"] is False
    assert rep_ep["shadow_error"] == "shadow_scan_timeout"
    assert rep_ep["shadow_coverage"]["pages"] == 1
    assert rep_ep["shadow_coverage"]["listed"] == 1
    assert rep_ep["shadow_coverage"]["failed_reads"] == 0

    # 2. Host subprocess timeout aligns with config.json feishu_mail.shadow_scan_timeout_seconds + 15s
    prep_cfg = _make_prepare_config(mdi, tmp_path / "host_cfg")
    cfg_json = tmp_path / "config" / "config.json"
    cfg_json.parent.mkdir(parents=True, exist_ok=True)
    cfg_json.write_text(json.dumps({"feishu_mail": {"shadow_scan_timeout_seconds": 480}}), encoding="utf-8")
    assert mdi._shadow_subprocess_timeout_seconds(prep_cfg) == 495.0

    # 3. Host fallback report preserves partial progress written by THIS child run on timeout
    exec_fb = "exec-r2-host-fb"
    child_partial = fmi.build_failed_shadow_compare_report(
        date_str="2026-12-04",
        period="PM",
        ingest_backend="shadow_compare",
        reason="shadow_scan_timeout",
        shadow_coverage={"pages": 6, "listed": 115, "more_unfetched": True, "failed_reads": 0, "mailboxes": {"user": {"pages": 6, "listed": 115, "more_unfetched": True}}},
        execution_id=exec_fb,
        shift_succeeded=True,
    )
    fmi.write_shadow_compare_report(tmp_path, child_partial, shift_succeeded=True)
    ok_fb, err_fb = mdi._ensure_failed_shadow_report_on_disk(
        prep_cfg,
        date_str="2026-12-04",
        period="PM",
        ingest_backend="shadow_compare",
        reason="shadow_scan_timeout",
        execution_id=exec_fb,
        overwrite=True,
        pre_spawn_report_sha=None,  # no report existed before spawn -> fresh child write
    )
    assert ok_fb is True and err_fb is None
    fb_path = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_2026-12-04_PM_{exec_fb}.json"
    fb_doc = json.loads(fb_path.read_text(encoding="utf-8"))
    assert fb_doc["all_green"] is False
    assert fb_doc["shadow_error"] == "shadow_scan_timeout"
    assert fb_doc["shadow_coverage"]["pages"] == 6
    assert fb_doc["shadow_coverage"]["listed"] == 115
    assert fb_doc["shadow_coverage"]["failed_reads"] == 0


def test_shadow_r3_same_call_backfill_clears_more_unfetched_and_stops_mid_page_once_matched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 1: Top scan budget is 1 page and the matching formal email sits on page 2
    (deep backfill in the SAME call), followed by another older item on page 2 and page 3:
    - Backfill matches the formal email, stops mid-page without fetching the remaining older
      message on page 2 (or page 3), clears `more_unfetched` back to `False`, and passes `all_green`.
    """
    import base64
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_l262_r3_bf", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_r3_bf", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    hkt = _tz(timedelta(hours=8))

    state_root = tmp_path / "inputs_r3_bf"
    (state_root / "attempts" / "PM").mkdir(parents=True, exist_ok=True)
    prev_pm_started = datetime(2026, 12, 4, 21, 0, tzinfo=hkt).timestamp()
    (state_root / "attempts" / "PM" / "2026-12-04.json").write_text(
        json.dumps({
            "schema": 1,
            "execution_id": "3" * 32,
            "period": "PM",
            "started_hkt_date": "2026-12-04",
            "authoritative_date": "2026-12-04",
            "started_unix": prev_pm_started,
            "phase": "complete",
            "result": {"ok": True},
        }),
        encoding="utf-8",
    )

    prior_ms = int(datetime(2026, 12, 4, 19, 30, tzinfo=hkt).timestamp() * 1000)
    early_match_ms = int(datetime(2026, 12, 4, 17, 0, tzinfo=hkt).timestamp() * 1000)
    eml_prior = (
        b"From: analyst@gs.com\r\nSubject: Prior\r\nMessage-ID: <prior-r3@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nPRIOR_R3"
    )
    eml_match = (
        b"From: analyst@gs.com\r\nSubject: Match\r\nMessage-ID: <match-p2@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nMATCH_P2_BODY"
    )
    fetched_ids: list[str] = []

    def _list_pages(_mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (folder_id, page_size)
        if page_token is None:
            return {"items": ["fm-p1-prior"], "has_more": True, "page_token": "tok-p2"}
        if page_token == "tok-p2":
            return {"items": ["fm-p2-match", "fm-p2-tail-unfetched"], "has_more": True, "page_token": "tok-p3"}
        raise AssertionError("Must not fetch page 3 after matching in backfill page 2")

    def _get_msg(_mb: str, mid: str) -> dict[str, Any]:
        fetched_ids.append(mid)
        if mid == "fm-p1-prior":
            return {
                "message_id": mid,
                "internal_date": str(prior_ms),
                "raw": base64.urlsafe_b64encode(eml_prior).decode("ascii"),
            }
        if mid == "fm-p2-match":
            return {
                "message_id": mid,
                "internal_date": str(early_match_ms),
                "raw": base64.urlsafe_b64encode(eml_match).decode("ascii"),
            }
        raise AssertionError(f"Must stop mid-page in backfill once matched; unexpectedly fetched {mid}")

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-r3-bf"
    proxy._deadline_monotonic = None
    proxy.list_messages.side_effect = _list_pages
    proxy.get_message.side_effect = _get_msg

    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config={
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "feishu_mail": {"user_folders": ["INBOX"], "max_top_pages": 1, "max_backfill_pages": 2},
        },
        date_str="2026-12-05",
        period="AM",
        prod_compare_items=[
            {
                "id": "g-p2-match",
                "source_type": "sales-notes",
                "rfc_message_id": "match-p2@gs.com",
                "body_sha256": fmi.canonical_body_sha256("MATCH_P2_BODY"),
                "image_count": 0,
            }
        ],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=False,
        execution_id="exec-r3-bf",
        inputs_state_root=state_root,
    )
    assert fetched_ids == ["fm-p1-prior", "fm-p2-match"]
    assert summary["more_unfetched"] is False
    assert summary["shadow_scan_complete"] is True
    assert summary["all_green"] is True
    assert summary["matched_by_rfc"] == 1
    assert summary["feishu_only_count"] == 0


def test_shadow_r4_stateless_shadow_ignores_stale_cursors_and_backfill_tokens(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 1: Shadow scans (both in-memory and SQLite shadow ledgers) NEVER read or write
    top/backfill cursors and ALWAYS cold-start from page 1 down to `count_floor_ms`:
    - Even if a prior shadow report carries a stale watermark + `backfill_page_token`, or the
      SQLite shadow ledger has a stale cursor row with a `backfill_page_token`, shadow scan
      ignores it, scans page 1 -> page 2 down to `count_floor_ms`, catches Saturday 02:00 HKT
      Feishu-only mail, fails `all_green`, and does NOT mutate or write any cursor.
    """
    import base64
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_l262_r4_cur", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_r4_cur", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    hkt = _tz(timedelta(hours=8))

    state_root = tmp_path / "inputs_r4_cur"
    (state_root / "attempts" / "PM").mkdir(parents=True, exist_ok=True)
    fri_pm_started = datetime(2026, 12, 4, 21, 0, tzinfo=hkt).timestamp()
    (state_root / "attempts" / "PM" / "2026-12-04.json").write_text(
        json.dumps({
            "schema": 1,
            "execution_id": "4" * 32,
            "period": "PM",
            "started_hkt_date": "2026-12-04",
            "authoritative_date": "2026-12-04",
            "started_unix": fri_pm_started,
            "phase": "complete",
            "result": {"ok": True},
        }),
        encoding="utf-8",
    )

    # Seed a prior green report with a stale cursor + backfill_page_token that would skip page 1/2
    mon_wm_ms = int(datetime(2026, 12, 7, 8, 30, tzinfo=hkt).timestamp() * 1000)
    prior_rep = fmi.build_shadow_compare_report(
        shadow_items=[],
        prod_items=[],
        date_str="2026-12-07",
        period="AM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=_good_cov(1, 0),
        prod_coverage=_good_cov(1, 0),
        shift_succeeded=True,
        execution_id="exec-r4-prior-ok",
    )
    prior_rep["shadow_scan_state"] = {
        "cursors": {
            "user:INBOX": {
                "mailbox_key": "user",
                "folder_id": "INBOX",
                "watermark_internal_date_ms": mon_wm_ms,
                "top_resume_page_token": None,
                "top_target_floor_ms": None,
                "backfill_page_token": "stale-skip-tok",
                "backfill_target_floor_ms": mon_wm_ms,
                "candidate_new_watermark_ms": mon_wm_ms,
                "updated_at": fmi.utc_now_iso(),
            }
        },
        "committed_ids": {},
    }
    fmi.write_shadow_compare_report(tmp_path, prior_rep, shift_succeeded=True)

    sat_07_ms = int(datetime(2026, 12, 5, 7, 0, tzinfo=hkt).timestamp() * 1000)
    sat_02_ms = int(datetime(2026, 12, 5, 2, 0, tzinfo=hkt).timestamp() * 1000)
    eml_noise = (
        b"From: notices@company.com\r\nSubject: Noise\r\nMessage-ID: <noise@company.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nNOISE"
    )
    eml_sat_sales = (
        b"From: analyst@gs.com\r\nSubject: Sat Early\r\nMessage-ID: <sat-02@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nSAT_02_BODY"
    )

    def _list_pages(_mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (folder_id, page_size)
        assert page_token != "stale-skip-tok", "Shadow scan must never resume a stale backfill cursor"
        if page_token is None:
            return {"items": ["fm-sat-07"], "has_more": True, "page_token": "tok-p2"}
        return {"items": ["fm-sat-02"], "has_more": False, "page_token": ""}

    def _get_msg(_mb: str, mid: str) -> dict[str, Any]:
        if mid == "fm-sat-07":
            return {
                "message_id": mid,
                "internal_date": str(sat_07_ms),
                "raw": base64.urlsafe_b64encode(eml_noise).decode("ascii"),
            }
        return {
            "message_id": mid,
            "internal_date": str(sat_02_ms),
            "raw": base64.urlsafe_b64encode(eml_sat_sales).decode("ascii"),
        }

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-r4-rerun"
    proxy._deadline_monotonic = None
    proxy.list_messages.side_effect = _list_pages
    proxy.get_message.side_effect = _get_msg

    # 1. In-memory shadow ledger ignores prior report cursor and writes no cursors
    summary_mem = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config={
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "feishu_mail": {"user_folders": ["INBOX"]},
        },
        date_str="2026-12-07",
        period="AM",
        prod_compare_items=[],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 0),
        write_report=False,
        execution_id="exec-r4-rerun",
        inputs_state_root=state_root,
    )
    assert summary_mem["all_green"] is False
    assert summary_mem["feishu_only_count"] == 1
    assert [m["feishu_message_id"] for m in summary_mem["_report"]["feishu_only_messages"]] == ["fm-sat-02"]
    assert summary_mem["_report"]["shadow_scan_state"]["cursors"] == {}

    # 2. SQLite shadow ledger ignores pre-existing stale cursor + backfill token and does not overwrite it
    sql_ledger = fmi.FeishuLedger(fmi.shadow_ledger_path(tmp_path))
    sql_ledger.upsert_cursor(
        "public",
        "INBOX",
        watermark_internal_date_ms=mon_wm_ms,
        backfill_page_token="stale-skip-tok",
        backfill_target_floor_ms=mon_wm_ms,
    )
    eml_sat_funda = (
        b"From: fundaai@substack.com\r\nSubject: Sat Funda\r\nMessage-ID: <sat-funda@substack.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nSAT_FUNDA_BODY"
    )
    proxy_pub = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_pub.execution_id = "exec-r4-rerun-sql"
    proxy_pub._deadline_monotonic = None
    proxy_pub.list_messages.side_effect = _list_pages
    proxy_pub.get_message.side_effect = lambda _mb, mid: (
        {
            "message_id": mid,
            "internal_date": str(sat_07_ms),
            "raw": base64.urlsafe_b64encode(eml_noise).decode("ascii"),
        }
        if mid == "fm-sat-07"
        else {
            "message_id": mid,
            "internal_date": str(sat_02_ms),
            "raw": base64.urlsafe_b64encode(eml_sat_funda).decode("ascii"),
        }
    )
    summary_sql = cli._run_feishu_shadow_mailboxes(
        proxy=proxy_pub,
        shadow_mailboxes=["public"],
        config={
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "feishu_mail": {"public_folders": ["INBOX"]},
        },
        date_str="2026-12-07",
        period="AM",
        prod_compare_items=[],
        ingest_backend="feishu_user_prod_plus_public_shadow",
        prod_coverage=_good_cov(1, 0),
        write_report=False,
        execution_id="exec-r4-rerun-sql",
        inputs_state_root=state_root,
    )
    assert summary_sql["all_green"] is False
    assert summary_sql["feishu_only_count"] == 1
    assert [m["feishu_message_id"] for m in summary_sql["_report"]["feishu_only_messages"]] == ["fm-sat-02"]
    # Cursor row untouched (never written by stateless shadow scan)
    cur_after = sql_ledger.get_cursor("public", "INBOX")
    assert cur_after is not None and cur_after["backfill_page_token"] == "stale-skip-tok"


def test_shadow_r3_attempts_only_lookup_inline_digest_state_root_and_symlink_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify R3 Items 3, 4, and 5:
    - Item 4: `_find_previous_successful_shift_started_ms` reads ONLY `attempts/{AM,PM}/<date>.json`
      with `phase=='complete'`, `result.ok is True`, and `started_unix`, ignoring `executions/*.json`.
    - Item 3: `_digest_argv(..., use_mail_proxy_stdin=True)` passes `--inputs-state-root`, while
      legacy Gmail (`use_mail_proxy_stdin=False`) stays untouched; `cmd_digest` forwards
      `inputs_state_root` to `_run_shadow_branch_safely`.
    - Item 5: `_shadow_subprocess_timeout_seconds(config)` follows a symlinked `config.json`.
    """
    from datetime import timezone as _tz

    cli = _load_module("test_cli_l262_r3_misc", CLI_SCRIPT)
    mdi = _load_module("test_mdi_l262_r3_misc", SCRIPTS_DIR / "market_digest_inputs.py")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.delenv("MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS", raising=False)
    hkt = _tz(timedelta(hours=8))

    # Item 4: executions/*.json with non-formal status='completed' is ignored; only attempts/ counts
    sr = tmp_path / "inputs_attempts_only"
    (sr / "executions").mkdir(parents=True, exist_ok=True)
    (sr / "attempts" / "PM").mkdir(parents=True, exist_ok=True)
    (sr / "attempts" / "AM").mkdir(parents=True, exist_ok=True)
    fake_exec_ts = datetime(2026, 12, 6, 12, 0, tzinfo=hkt).timestamp()
    (sr / "executions" / f"{uuid.uuid4()}.json").write_text(
        json.dumps({
            "period": "PM",
            "started_hkt_date": "2026-12-06",
            "status": "completed",
            "started_unix": fake_exec_ts,
        }),
        encoding="utf-8",
    )
    # Incomplete newer attempt is skipped; older complete+ok attempt is returned
    fri_am_ts = datetime(2026, 12, 4, 9, 0, tzinfo=hkt).timestamp()
    fri_pm_failed_ts = datetime(2026, 12, 4, 21, 0, tzinfo=hkt).timestamp()
    (sr / "attempts" / "PM" / "2026-12-04.json").write_text(
        json.dumps({
            "schema": 1,
            "execution_id": "5" * 32,
            "period": "PM",
            "started_hkt_date": "2026-12-04",
            "started_unix": fri_pm_failed_ts,
            "phase": "digest_claimed",
            "result": {"ok": False},
        }),
        encoding="utf-8",
    )
    (sr / "attempts" / "AM" / "2026-12-04.json").write_text(
        json.dumps({
            "schema": 1,
            "execution_id": "6" * 32,
            "period": "AM",
            "started_hkt_date": "2026-12-04",
            "authoritative_date": "2026-12-04",
            "started_unix": fri_am_ts,
            "phase": "complete",
            "result": {"ok": True},
        }),
        encoding="utf-8",
    )
    assert (
        cli._find_previous_successful_shift_started_ms(
            state_root=sr,
            date_str="2026-12-07",
            period="AM",
        )
        == int(fri_am_ts * 1000)
    )

    # Item 3: _digest_argv includes --inputs-state-root ONLY for Feishu proxy mode (not legacy Gmail)
    prep_cfg = _make_prepare_config(mdi, tmp_path / "host_r3_argv")
    argv_gmail = mdi._digest_argv(prep_cfg, "AM", use_mail_proxy_stdin=False)
    assert "--inputs-state-root" not in argv_gmail
    argv_feishu = mdi._digest_argv(prep_cfg, "AM", use_mail_proxy_stdin=True)
    assert "--mail-proxy-stdin" in argv_feishu
    assert "--inputs-state-root" in argv_feishu
    assert argv_feishu[argv_feishu.index("--inputs-state-root") + 1] == str(prep_cfg.state_root)

    # Item 5: Symlinked config.json is followed by _shadow_subprocess_timeout_seconds
    real_cfg = tmp_path / "real_config.json"
    real_cfg.write_text(json.dumps({"feishu_mail": {"shadow_scan_timeout_seconds": 360}}), encoding="utf-8")
    link_cfg = tmp_path / "config" / "config.json"
    link_cfg.parent.mkdir(parents=True, exist_ok=True)
    link_cfg.symlink_to(real_cfg)
    assert link_cfg.is_symlink() and link_cfg.is_file()
    assert mdi._shadow_subprocess_timeout_seconds(prep_cfg) == 375.0


def test_shadow_r4_backfill_page_incomplete_checked_before_early_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 2: When a backfill page returns `has_more=True` with missing `page_token`
    (`page_incomplete=True`), `page_incomplete` MUST mark coverage incomplete even if all
    formal emails matched on that page (no false green).
    """
    import base64
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_l262_r4_inc", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_r4_inc", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.delenv("DALTON_MARKET_DIGEST_STATE_ROOT", raising=False)
    hkt = _tz(timedelta(hours=8))

    prior_ms = int(datetime(2026, 12, 4, 6, 0, tzinfo=hkt).timestamp() * 1000)
    early_match_ms = int(datetime(2026, 12, 4, 4, 0, tzinfo=hkt).timestamp() * 1000)
    eml_prior = (
        b"From: analyst@gs.com\r\nSubject: Prior\r\nMessage-ID: <prior-inc@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nPRIOR_INC"
    )
    eml_match = (
        b"From: analyst@gs.com\r\nSubject: Match\r\nMessage-ID: <match-inc@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\nMATCH_INC_BODY"
    )

    def _list_pages(_mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (folder_id, page_size)
        if page_token is None:
            return {"items": ["fm-p1"], "has_more": True, "page_token": "tok-p2"}
        # Malformed pagination: claims has_more=True without a page_token!
        return {"items": ["fm-p2-match"], "has_more": True, "page_token": ""}

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = "exec-r4-inc"
    proxy._deadline_monotonic = None
    proxy.list_messages.side_effect = _list_pages
    proxy.get_message.side_effect = lambda _mb, mid: (
        {
            "message_id": mid,
            "internal_date": str(prior_ms),
            "raw": base64.urlsafe_b64encode(eml_prior).decode("ascii"),
        }
        if mid == "fm-p1"
        else {
            "message_id": mid,
            "internal_date": str(early_match_ms),
            "raw": base64.urlsafe_b64encode(eml_match).decode("ascii"),
        }
    )

    summary = cli._run_feishu_shadow_mailboxes(
        proxy=proxy,
        shadow_mailboxes=["user"],
        config={
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "feishu_mail": {"user_folders": ["INBOX"], "max_top_pages": 1, "max_backfill_pages": 2},
        },
        date_str="2026-12-04",
        period="PM",
        prod_compare_items=[
            {
                "id": "g-match-inc",
                "source_type": "sales-notes",
                "rfc_message_id": "match-inc@gs.com",
                "body_sha256": fmi.canonical_body_sha256("MATCH_INC_BODY"),
                "image_count": 0,
            }
        ],
        ingest_backend="shadow_compare_user_only",
        prod_coverage=_good_cov(1, 1),
        write_report=False,
        execution_id="exec-r4-inc",
    )
    assert summary["matched_by_rfc"] == 1
    assert summary["more_unfetched"] is True
    assert summary["shadow_scan_complete"] is False
    assert summary["all_green"] is False
    assert "shadow_coverage_incomplete" in summary["all_green_reasons"]


def test_shadow_r4_host_passes_shadow_timeout_seconds_to_child_and_child_honors_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 3: Host computes shadow scan timeout once, passes `--shadow-timeout-seconds <val>`
    to the shadow child, and sets subprocess timeout to `val + 15s`; child honors the flag over
    any different value in its own config dict.
    """
    from io import StringIO
    import time as _time

    fmi = _load_module("test_fmi_l262_r4_to", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_l262_r4_to", CLI_SCRIPT)
    mdi = _load_module("test_mdi_l262_r4_to", SCRIPTS_DIR / "market_digest_inputs.py")
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.delenv("MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS", raising=False)

    prep_cfg = _make_prepare_config(mdi, tmp_path / "host_r4_to")
    cfg_json = tmp_path / "config" / "config.json"
    cfg_json.parent.mkdir(parents=True, exist_ok=True)
    cfg_json.write_text(json.dumps({"feishu_mail": {"shadow_scan_timeout_seconds": 300}}), encoding="utf-8")

    seen_calls: list[tuple[list[str], float]] = []

    def _capture_runner(argv: list[str], **kw: Any) -> Any:
        seen_calls.append((list(argv), float(kw["timeout_seconds"])))
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({
                "ok": True,
                "date": "2026-12-04",
                "period": "PM",
                "shadow_compare": {"ok": False, "all_green": False, "shadow_error": "shadow_scan_timeout", "report_written": False, "failed_reads": 0, "prod_failed_reads": 0},
            }),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=99001,
            still_running=False,
        )

    fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)
    s_desc = json.dumps({"execution_id": "exec-r4-to", "ingest_backend": "shadow_compare_user_only"}).encode("utf-8") + b"\n"
    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc)),
    ):
        mdi._run_isolated_shadow_subprocess(
            prep_cfg,
            prep_cfg.state_root,
            None,
            period="PM",
            date_str="2026-12-04",
            exec_ident="exec-r4-to",
            runner=_capture_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
            formal_empty_shift=True,
            formal_coverage=_good_cov(1, 0),
        )
    assert len(seen_calls) == 1
    argv_seen, sub_timeout = seen_calls[0]
    assert "--shadow-timeout-seconds" in argv_seen
    assert float(argv_seen[argv_seen.index("--shadow-timeout-seconds") + 1]) == 300.0
    assert sub_timeout == 315.0

    # Child `cmd_shadow_compare` honors `--shadow-timeout-seconds 0.03` even when config says 480s
    slow_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    slow_proxy.production_source = "legacy_gws"
    slow_proxy.shadow_source = "user_only"
    slow_proxy.ingest_backend = "shadow_compare_user_only"
    slow_proxy.execution_id = "exec-r4-child-flag"
    slow_proxy._deadline_monotonic = None

    def _slow_list(*_a: Any, **_kw: Any) -> dict[str, Any]:
        _time.sleep(0.06)
        return {"items": ["m1"], "has_more": False, "page_token": ""}

    slow_proxy.list_messages.side_effect = _slow_list
    desc = {
        "uds_socket_path": "/tmp/unused.sock",
        "session_secret": "sec",
        "production_source": "legacy_gws",
        "shadow_source": "user_only",
        "ingest_backend": "shadow_compare_user_only",
        "execution_id": "exec-r4-child-flag",
    }
    out_buf = StringIO()
    with (
        patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "feishu_ingest_helpers", return_value=fmi),
        patch.object(fmi, "FeishuMailProxyClient", return_value=slow_proxy),
        patch.object(cli, "output", side_effect=lambda d: out_buf.write(json.dumps(d))),
    ):
        cli.cmd_shadow_compare(
            SimpleNamespace(
                period="PM",
                date="2026-12-04",
                mail_proxy_stdin=True,
                formal_digest_file=None,
                formal_empty_shift=True,
                formal_coverage_json=json.dumps(_good_cov(1, 0)),
                inputs_state_root=None,
                shadow_timeout_seconds=0.03,
            ),
            {
                "email_sources": {"domains": ["gs.com"], "priority_senders": []},
                "feishu_mail": {"shadow_scan_timeout_seconds": 480},
            },
        )
    parsed = json.loads(out_buf.getvalue())
    assert parsed["shadow_compare"]["ok"] is False
    assert parsed["shadow_compare"]["all_green"] is False
    assert parsed["shadow_compare"]["shadow_error"] == "shadow_scan_timeout"
