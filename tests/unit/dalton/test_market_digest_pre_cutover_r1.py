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

    # 3. Gmail duplicate ID in prod_items: even if Feishu has 2 matching records,
    #    each unique Gmail ID may pair at most once and report MUST fail!
    rep_gdup = fmi.build_shadow_compare_report(
        shadow_items=[
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-a",
                "source_type": "sales-notes",
                "rfc_message_id": "rfc-gdup@gs.com",
                "body_sha256": sha_a,
                "image_count": 0,
            },
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-b",
                "source_type": "sales-notes",
                "rfc_message_id": "rfc-gdup@gs.com",
                "body_sha256": sha_a,
                "image_count": 0,
            },
        ],
        prod_items=[
            {
                "id": "g-same",
                "source_type": "sales-notes",
                "rfc_message_id": "rfc-gdup@gs.com",
                "body_sha256": sha_a,
                "image_count": 0,
            },
            {
                "id": "g-same",
                "source_type": "sales-notes",
                "rfc_message_id": "rfc-gdup@gs.com",
                "body_sha256": sha_a,
                "image_count": 0,
            },
        ],
        date_str="2026-12-01",
        period="AM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=_good_cov(1, 2),
        prod_coverage=_good_cov(1, 2),
        shift_succeeded=True,
        execution_id="exec-a1-gdup",
    )
    assert rep_gdup["all_green"] is False
    assert "prod_duplicate_message_id" in rep_gdup["all_green_reasons"]
    assert rep_gdup["matched_by_rfc"] == 1
    assert len(rep_gdup["feishu_only_messages"]) == 1

    # 4. CLI multi-folder scan where same feishu_message_id returns different body on 2nd folder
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


def test_a3_shadow_strict_pagination_and_mail_fetch_pages_listed_not_zeroed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3:
    - Shadow scan strictly validates pagination: missing `items`, missing `has_more`,
      and `has_more=True` without `page_token` each record an explicit failure reason.
    - Explicit empty `items: []` with `has_more: False` succeeds cleanly.
    - `_sanitize_mail_fetch` rejects missing or wrong-type `pages` / `listed` (never coerces to 0).
    - `build_shadow_compare_report` rejects missing or wrong-type `pages` / `listed` in coverage.
    """
    fmi = _load_module("test_fmi_a3", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_a3", CLI_SCRIPT)
    mdi = _load_module("test_mdi_a3", SCRIPTS_DIR / "market_digest_inputs.py")
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"]},
    }

    bad_pages = [
        ({"has_more": False}, "shadow_pagination_missing_items"),
        ({"items": "not-a-list", "has_more": False}, "shadow_pagination_missing_items"),
        ({"items": []}, "shadow_pagination_missing_has_more"),
        ({"items": [], "has_more": "false"}, "shadow_pagination_missing_has_more"),
        ({"items": [], "has_more": True}, "shadow_pagination_missing_page_token"),
        ({"items": [], "has_more": True, "page_token": "   "}, "shadow_pagination_missing_page_token"),
    ]
    for page_resp, expected_reason in bad_pages:
        proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        proxy.execution_id = "exec-a3-page"
        proxy.list_messages.return_value = page_resp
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
            execution_id="exec-a3-page",
        )
        assert summary["ok"] is False
        assert summary["all_green"] is False
        assert expected_reason in summary["all_green_reasons"], (page_resp, summary)
        assert report["all_green"] is False
        assert expected_reason in report["all_green_reasons"]

    # Explicit empty list + has_more=False -> green
    ok_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    ok_proxy.execution_id = "exec-a3-empty-ok"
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
        execution_id="exec-a3-empty-ok",
    )
    assert ok_summary["ok"] is True
    assert ok_summary["all_green"] is True
    assert ok_report["all_green"] is True

    # `_sanitize_mail_fetch` MUST NOT coerce missing or bad-typed pages / listed to 0
    assert mdi._sanitize_mail_fetch({"pages": 0, "listed": 0, "more_unfetched": False, "failed_reads": 0}) == {
        "pages": 0,
        "listed": 0,
        "more_unfetched": False,
        "failed_reads": 0,
    }
    for bad_fetch in [
        {"listed": 0, "more_unfetched": False, "failed_reads": 0},
        {"pages": 1, "more_unfetched": False, "failed_reads": 0},
        {"pages": "1", "listed": 0, "more_unfetched": False, "failed_reads": 0},
        {"pages": True, "listed": 0, "more_unfetched": False, "failed_reads": 0},
        {"pages": -1, "listed": 0, "more_unfetched": False, "failed_reads": 0},
        {"pages": 1, "listed": None, "more_unfetched": False, "failed_reads": 0},
        {"pages": 1, "listed": False, "more_unfetched": False, "failed_reads": 0},
        {"pages": 1, "listed": -2, "more_unfetched": False, "failed_reads": 0},
    ]:
        assert mdi._sanitize_mail_fetch(bad_fetch) is None, bad_fetch

    # Coverage with missing/bad pages or listed in build_shadow_compare_report MUST fail
    rep_bad_cov = fmi.build_shadow_compare_report(
        shadow_items=[],
        prod_items=[],
        date_str="2026-12-01",
        period="AM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=_good_cov(1, 0),
        prod_coverage={"pages": "bad", "listed": 0, "more_unfetched": False, "failed_reads": 0},
        shift_succeeded=True,
        execution_id="exec-a3-cov",
    )
    assert rep_bad_cov["all_green"] is False
    assert "prod_coverage_missing" in rep_bad_cov["all_green_reasons"]
    assert rep_bad_cov["prod_coverage"]["pages"] is None


def test_a4_shadow_formal_archive_validates_str_id_and_explicit_body_length(
    tmp_path: Path,
) -> None:
    """A4:
    - Shadow archive extraction requires non-empty string `id` (never coerces int/bool/list).
    - Requires explicit non-negative integer `body_length` (missing/None/bool/str/negative fails).
    - Keeps specific error reasons and leaves formal archive format unchanged.
    """
    cli = _load_module("test_cli_a4", CLI_SCRIPT)

    def _refetch_stub(eid: str) -> dict[str, Any]:
        import base64

        return {
            "id": eid,
            "payload": {
                "headers": [{"name": "Message-ID", "value": f"<{eid}@gs.com>"}],
                "mimeType": "text/plain",
                "body": {"data": base64.urlsafe_b64encode(b"PARTIAL").decode("ascii")},
            },
        }

    # Non-string IDs must be rejected
    for bad_id in [123, True, ["g-1"], None, "", "   "]:
        items, _cov, err = cli._extract_shadow_compare_from_formal_digest(
            {"emails": [{"id": bad_id, "body": "abc", "body_length": 3}], "mail_fetch": _good_cov()},
            data_root=tmp_path,
            fetch_gmail_message_fn=_refetch_stub,
        )
        assert items is None
        assert err == "shadow_formal_output_invalid_id", (bad_id, err)

    # Missing body_length must be rejected (cannot be treated as 0)
    items_miss, _cov, err_miss = cli._extract_shadow_compare_from_formal_digest(
        {"emails": [{"id": "g-1", "body": "PARTIAL"}], "mail_fetch": _good_cov()},
        data_root=tmp_path,
        fetch_gmail_message_fn=_refetch_stub,
    )
    assert items_miss is None
    assert err_miss == "shadow_formal_output_missing_body_length"

    # Wrong-type or negative body_length must be rejected (False/None/str/float/-1)
    for bad_len in [False, True, None, "7", 7.0, -1]:
        items_bl, _cov, err_bl = cli._extract_shadow_compare_from_formal_digest(
            {"emails": [{"id": "g-1", "body": "PARTIAL", "body_length": bad_len}], "mail_fetch": _good_cov()},
            data_root=tmp_path,
            fetch_gmail_message_fn=_refetch_stub,
        )
        assert items_bl is None
        assert err_bl == "shadow_formal_output_invalid_body_length", (bad_len, err_bl)

    # Explicit 0 body_length is valid
    items_ok, _cov, err_ok = cli._extract_shadow_compare_from_formal_digest(
        {"emails": [{"id": "g-zero", "body": "", "body_length": 0}], "mail_fetch": _good_cov()},
        data_root=tmp_path,
        fetch_gmail_message_fn=_refetch_stub,
    )
    assert err_ok is None
    assert items_ok is not None and len(items_ok) == 1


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
    assert fmi.count_consecutive_green_shadow_shifts(
        tmp_path, required=1, state_root=cfg.state_root
    )["ready_for_cutover"] is True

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
    streak_after_wf = fmi.count_consecutive_green_shadow_shifts(
        tmp_path, required=1, state_root=cfg.state_root
    )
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
    assert fmi.count_consecutive_green_shadow_shifts(
        tmp_path, required=1, state_root=cfg.state_root
    )["ready_for_cutover"] is True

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
    streak_after_rej = fmi.count_consecutive_green_shadow_shifts(
        tmp_path, required=1, state_root=cfg.state_root
    )
    assert streak_after_rej["consecutive_green"] == 0
    assert streak_after_rej["ready_for_cutover"] is False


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
        fmi.write_shadow_compare_report(tmp_path, rep, shift_succeeded=True)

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


def test_a8_no_new_emails_clears_stale_mail_fetch_when_sanitize_returns_none(
    tmp_path: Path,
) -> None:
    """A8:
    - In `_capture_digest` empty (`no_new_emails`) branch, if `_sanitize_mail_fetch` returns None,
      any prior `mail_fetch` on `attempt["digest"]` MUST be popped so the empty shift fails
      shadow entry with `empty_shift_coverage_missing`.
    """
    from datetime import timezone as _tz

    mdi = _load_module("test_mdi_a8", SCRIPTS_DIR / "market_digest_inputs.py")
    cfg = _make_prepare_config(mdi, tmp_path / "a8")
    mdi._mkdir(cfg.state_root)
    now_hkt = datetime(2026, 12, 1, 9, 0, tzinfo=_tz(timedelta(hours=8)))
    att = mdi._new_attempt(cfg, "AM", "2026-12-01", now_hkt)
    mdi._attach_state(att, cfg.state_root)
    # Seed a stale valid mail_fetch from an earlier cycle
    att["digest"]["mail_fetch"] = _good_cov(1, 0)

    child = mdi.ChildResult(
        returncode=0,
        stdout=json.dumps(
            {
                "ok": True,
                "status": "no_new_emails",
                "date": "2026-12-01",
                "period": "AM",
                "count": 0,
                "mail_fetch": {"pages": 1, "listed": 0, "more_unfetched": False},  # missing failed_reads!
            }
        ),
        stdout_truncated=False,
        stderr_byte_count=0,
        stderr_truncated=False,
        timed_out=False,
        pid=96088,
        still_running=False,
    )
    res = mdi._capture_digest(cfg, cfg.state_root, att, child)
    assert res == "ready"
    assert "mail_fetch" not in att["digest"]


# ===========================================================================
# Group B: Feishu formal production mode data safety (B1-B6)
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
    vec_conn.close()


def test_b2_cli_and_host_preserve_older_candidate_with_unique_emails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2:
    - Batch A (older commit) fails atomic replace leaving candidate A with emails {m1, m_only_a}.
    - Batch B (newer commit) is published with emails {m1, m_only_b} (missing `m_only_a`).
    - Both CLI `_promote_committed_candidates_for_file` and host `_recover_committed_candidate_for_date`
      MUST preserve candidate A because formal snapshot does NOT contain `m_only_a`!
    - When formal snapshot DOES contain all emails of candidate A, candidate A MAY be deleted.
    """
    fmi = _load_module("test_fmi_b2", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b2", CLI_SCRIPT)
    mdi = _load_module("test_mdi_b2", SCRIPTS_DIR / "market_digest_inputs.py")

    def _seed_scenario(root: Path, *, include_a_in_formal: bool) -> tuple[Path, Path, Path, sqlite3.Connection]:
        out_dir = root / "skills" / "market-digest" / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        vec_path = root / "skills" / "market-digest" / "vectors.db"
        vec_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(vec_path))
        fmi.ensure_batch_commit_table(conn)
        fmi.ensure_dedupe_table(conn)
        fmi.record_batch_commit(
            conn,
            batch_id="2026-12-01_AM_batchA",
            ingest_backend="feishu_user_only",
            date_str="2026-12-01",
            period="AM",
            snapshot_published=False,
            commit=True,
        )
        fmi.record_batch_commit(
            conn,
            batch_id="2026-12-01_AM_batchB",
            ingest_backend="feishu_user_only",
            date_str="2026-12-01",
            period="AM",
            snapshot_published=True,
            commit=True,
        )
        out_file = out_dir / "digest_2026-12-01_AM.json"
        formal_emails = [
            {"id": "m1", "from": "a@gs.com", "subject": "S1", "date": "2026-12-01", "body": "B1"},
            {"id": "m_only_b", "from": "b@gs.com", "subject": "SB", "date": "2026-12-01", "body": "BB"},
        ]
        if include_a_in_formal:
            formal_emails.append(
                {"id": "m_only_a", "from": "a@gs.com", "subject": "SA", "date": "2026-12-01", "body": "BA"}
            )
        out_file.write_text(
            json.dumps(
                {
                    "ok": True,
                    "status": "emails_fetched",
                    "date": "2026-12-01",
                    "period": "AM",
                    "emails": formal_emails,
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

    # 1. CLI: formal missing m_only_a -> MUST preserve cand_a
    cli_root_1 = tmp_path / "cli_missing"
    _od1, out1, cand1, conn1 = _seed_scenario(cli_root_1, include_a_in_formal=False)
    monkeypatch.setattr(cli, "DATA_ROOT", cli_root_1)
    cli._promote_committed_candidates_for_file(
        out1, [cand1], conn1, expected_date="2026-12-01", expected_period="AM"
    )
    assert cand1.exists(), "CLI must preserve older candidate containing emails absent from formal snapshot"
    conn1.close()

    # 2. CLI: formal contains m_only_a -> safe to delete cand_a
    cli_root_2 = tmp_path / "cli_covered"
    _od2, out2, cand2, conn2 = _seed_scenario(cli_root_2, include_a_in_formal=True)
    monkeypatch.setattr(cli, "DATA_ROOT", cli_root_2)
    cli._promote_committed_candidates_for_file(
        out2, [cand2], conn2, expected_date="2026-12-01", expected_period="AM"
    )
    assert not cand2.exists(), "CLI should delete older candidate once all its emails are in formal snapshot"
    conn2.close()

    # 3. Host: formal missing m_only_a -> MUST preserve cand_a
    host_root_1 = tmp_path / "host_missing"
    _od3, _out3, cand3, conn3 = _seed_scenario(host_root_1, include_a_in_formal=False)
    conn3.close()
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(host_root_1))
    cfg_h1 = _make_prepare_config(mdi, host_root_1)
    mdi._recover_committed_candidate_for_date(cfg_h1, "2026-12-01", "AM")
    assert cand3.exists(), "Host must preserve older candidate containing emails absent from formal snapshot"

    # 4. Host: formal contains m_only_a -> safe to delete cand_a
    host_root_2 = tmp_path / "host_covered"
    _od4, _out4, cand4, conn4 = _seed_scenario(host_root_2, include_a_in_formal=True)
    conn4.close()
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(host_root_2))
    cfg_h2 = _make_prepare_config(mdi, host_root_2)
    mdi._recover_committed_candidate_for_date(cfg_h2, "2026-12-01", "AM")
    assert not cand4.exists(), "Host should delete older candidate once all its emails are in formal snapshot"


@pytest.mark.asyncio
async def test_b3_render_single_lock_single_version_state_and_recheck_realpath_under_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3:
    1. Publish and remove MUST share ONE lock and ONE version state under `_digest_fence_root()`
       (ZERO `.digest-lock` or `.digest-gen` files in `_digest_stage_root()`).
    2. After acquiring the target lock, the script MUST re-resolve `realpath` of the raw target;
       if the target symlink was repointed to another file before lock acquisition completed,
       it MUST re-lock the new canonical target and check that target's version state instead of
       mutating another file under the old lock!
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
    with (
        patch.object(render_mod, "bulk_upsert_files", create_autospec(render_mod.bulk_upsert_files, return_value=1)),
        patch.object(render_mod, "delete_file_rows", create_autospec(render_mod.delete_file_rows, return_value=1)),
    ):
        await render_mod.write_conversation_file_to_backend(
            "ws-b3", rel_path, "# B3_V1\n", backend=be, write_guard=_guard(1, 1), date_et="2026-12-01"
        )
        await render_mod.remove_conversation_file_from_backend(
            "ws-b3", rel_path, backend=be, write_guard=_guard(2, 2), date_et="2026-12-01"
        )

    # Part 1: Strictly ONE lock & ONE version state in fixed_fence; ZERO .digest-lock / .digest-gen!
    assert list(fixed_fence.rglob("lock")) != []
    assert list(fixed_fence.rglob("ver.json")) != []
    assert list(stage_root.rglob(".digest-lock")) == [] if stage_root.exists() else True
    assert list(stage_root.rglob(".digest-gen")) == [] if stage_root.exists() else True
    assert list(fixed_fence.rglob(".digest-lock")) == []
    assert list(fixed_fence.rglob(".digest-gen")) == []

    # Part 2: Symlink repointed between initial realpath lookup and post-flock check!
    # File A has no version; File B is ALREADY at version (5, 5) (revoked/removed).
    # Link initially points to A, then flips to B right before flock returns ->
    # post-lock realpath re-resolution MUST acquire B's lock, see (5, 5), and reject stale (1, 1)!
    backing = tmp_path / "b3_backing"
    backing.mkdir()
    file_a = backing / "a.md"
    file_b = backing / "b.md"
    file_a.write_text("# A_INIT\n", encoding="utf-8")
    file_b.write_text("# B_NEWEST\n", encoding="utf-8")
    link_p = ws_dir / "conversations" / "swap.md"
    link_p.symlink_to(file_a)

    # First advance file_b's version state to (5, 5)
    with patch.object(render_mod, "bulk_upsert_files", create_autospec(render_mod.bulk_upsert_files, return_value=1)):
        be_b = create_autospec(SandboxBackend, instance=True)
        be_b.normalize_path.side_effect = lambda _rel: str(file_b)
        be_b.aexecute.side_effect = _local_exec
        await render_mod.write_conversation_file_to_backend(
            "ws-b3-b", "conversations/b.md", "# B_V5\n", backend=be_b, write_guard=_guard(5, 5), date_et="2026-12-01"
        )

    # Run inline publish script with an injected hook that swaps symlink link_p -> file_b on first flock!
    import base64
    import hashlib
    import zlib

    stale_bytes = b"# STALE_V1_SHOULD_NOT_OVERWRITE_B\n"
    b64_z = base64.b64encode(zlib.compress(stale_bytes)).decode("ascii")
    sha = hashlib.sha256(stale_bytes).hexdigest()
    hook_prefix = (
        "import fcntl as _f, os as _o\n"
        "_orig_flock = _f.flock\n"
        "_swapped = {'done': False}\n"
        f"_link_p = {str(link_p)!r}\n"
        f"_file_b = {str(file_b)!r}\n"
        "def _hook_flock(fd, op):\n"
        "    res = _orig_flock(fd, op)\n"
        "    if not _swapped['done'] and (op & _f.LOCK_EX):\n"
        "        _swapped['done'] = True\n"
        "        _o.unlink(_link_p)\n"
        "        _o.symlink(_file_b, _link_p)\n"
        "    return res\n"
        "_f.flock = _hook_flock\n"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        hook_prefix + render_mod._SANDBOX_PUBLISH_INLINE_SCRIPT,
        str(link_p),
        b64_z,
        sha,
        "1",
        "1",
        str(fixed_fence),
        "",
        str(ws_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out_b, err_b = await proc.communicate()
    out_text = (out_b + err_b).decode("utf-8", errors="replace")
    assert proc.returncode == 42, f"expected stale rejection (42), got rc={proc.returncode}, out={out_text}"
    assert "DIGEST_STALE_VERSION" in out_text
    assert file_b.read_text(encoding="utf-8") == "# B_V5\n"
    assert file_a.read_text(encoding="utf-8") == "# A_INIT\n"


def test_b4_non_utf8_formal_digest_treated_as_corrupt_refuses_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B4:
    - A formal digest file that cannot be decoded as UTF-8 MUST be treated as corrupt:
      refuse to overwrite it, record explicit failure reason (`formal_snapshot_corrupt_utf8`),
      and NEVER treat it as an empty snapshot!
    """
    fmi = _load_module("test_fmi_b4", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b4", CLI_SCRIPT)
    mdi = _load_module("test_mdi_b4", SCRIPTS_DIR / "market_digest_inputs.py")

    out_dir = tmp_path / "skills" / "market-digest" / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "digest_2026-12-01_AM.json"
    corrupt_bytes = b'\xff\xfe{"ok": true, "emails": []}'
    out_file.write_bytes(corrupt_bytes)

    vec_path = tmp_path / "skills" / "market-digest" / "vectors.db"
    vec_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "DIGEST_OUTPUT_DIR", out_dir)
    monkeypatch.setattr(cli, "DB_PATH", vec_path)
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))

    vec_conn = cli.init_feishu_db()
    fmi.record_batch_commit(
        vec_conn,
        batch_id="2026-12-01_AM_cand1",
        ingest_backend="feishu_user_only",
        date_str="2026-12-01",
        period="AM",
        snapshot_published=False,
        commit=True,
    )
    cand = out_dir / ".digest_2026-12-01_AM.json.candidate.2026-12-01_AM_cand1.123.tmp"
    cand.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-12-01",
                "period": "AM",
                "emails": [{"id": "new-1", "from": "a@gs.com", "body": "B"}],
                "mail_commit": {"batch_id": "2026-12-01_AM_cand1", "ingest_backend": "feishu_user_only"},
            }
        ),
        encoding="utf-8",
    )

    # 1. CLI candidate recovery MUST NOT overwrite non-UTF-8 formal file
    promoted_cli = cli._promote_committed_candidates_for_file(
        out_file, [cand], vec_conn, expected_date="2026-12-01", expected_period="AM"
    )
    assert promoted_cli is False
    assert out_file.read_bytes() == corrupt_bytes
    assert cand.exists()

    # 2. Host candidate recovery MUST NOT overwrite non-UTF-8 formal file
    cfg = _make_prepare_config(mdi, tmp_path)
    promoted_host = mdi._recover_committed_candidate_for_date(cfg, "2026-12-01", "AM")
    assert promoted_host is False
    assert out_file.read_bytes() == corrupt_bytes
    assert cand.exists()

    # 3. `_load_committed_prior_snapshot` MUST raise CorruptFormalSnapshotError (never return empty)
    with pytest.raises(cli.CorruptFormalSnapshotError) as exc_corrupt:
        cli._load_committed_prior_snapshot(
            out_file, vec_conn, expected_date="2026-12-01", expected_period="AM"
        )
    assert exc_corrupt.value.code == "formal_snapshot_corrupt_utf8"
    assert out_file.read_bytes() == corrupt_bytes
    vec_conn.close()


def test_b5_first_snapshot_writes_image_ingestion_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5:
    - First formal snapshot written before `process_image_queue()` finishes MUST include
      `"image_ingestion": {"status": "pending"}` in Feishu formal mode, mixed mode, and Gmail core.
    """
    fmi = _load_module("test_fmi_b5", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    cli = _load_module("test_cli_b5", CLI_SCRIPT)
    monkeypatch.setattr(cli, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "DIGEST_OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(cli, "DB_PATH", tmp_path / "vectors.db")
    (tmp_path / "output").mkdir(parents=True, exist_ok=True)

    # 1. `_build_digest_snapshot_payload` defaults None or empty dict to {"status": "pending"}
    _m1, p1 = cli._build_digest_snapshot_payload(
        [],
        [{"id": "e1", "from": "a@gs.com", "body": "B"}],
        date_str="2026-12-01",
        period="AM",
        total_chunks=1,
        funda_ingestion={"status": "skipped"},
        mail_fetch=_good_cov(1, 1),
        image_ingestion=None,
    )
    assert p1["image_ingestion"] == {"status": "pending"}
    _m2, p2 = cli._build_digest_snapshot_payload(
        [],
        [{"id": "e1", "from": "a@gs.com", "body": "B"}],
        date_str="2026-12-01",
        period="AM",
        total_chunks=1,
        funda_ingestion={"status": "skipped"},
        mail_fetch=_good_cov(1, 1),
        image_ingestion={},
    )
    assert p2["image_ingestion"] == {"status": "pending"}

    # 2. Feishu formal `_commit_feishu_production_batch` writes `"image_ingestion": {"status": "pending"}`
    vec_conn = cli.init_feishu_db()
    out_file = tmp_path / "output" / "digest_2026-12-01_AM.json"
    dkey, norm_rfc, body_sha = fmi.compute_mail_dedupe_key("b5@gs.com", "B5 body")
    mail_obj = {
        "id": "feishu:user:fm-b5",
        "from": "analyst@gs.com",
        "subject": "B5",
        "date": "2026-12-01",
        "body": "B5 body",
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
        "emails": [mail_obj],
        "staged_items": [
            {
                "mailbox_key": "user",
                "feishu_message_id": "fm-b5",
                "source_type": "sales-notes",
                "mail": mail_obj,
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
    cfg = {"email_sources": {"domains": ["gs.com"], "priority_senders": []}, "embedding": {"model": "stub"}}
    with (
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, return_value=[[0.1, 0.2]])),
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
    ):
        cli._commit_feishu_production_batch(
            prod_res,
            proxy=proxy,
            config=cfg,
            date_str="2026-12-01",
            period="AM",
            out_file=out_file,
            vec_conn=vec_conn,
        )
    persisted = json.loads(out_file.read_text(encoding="utf-8"))
    assert persisted["image_ingestion"] == {"status": "pending"}
    vec_conn.close()


def test_b6_gmail_rollback_ignores_still_running_feishu_attempt_and_resume_refuses(
    tmp_path: Path,
) -> None:
    """B6:
    - When switching back to Gmail (`legacy_gws` / shadow mode), an incomplete Feishu production
      attempt whose `digest.still_running` is True (even with a live PID such as `os.getpid()`)
      MUST be recognized as incompatible by `_is_incompatible_incomplete_feishu_attempt`.
    - `_resume` MUST NOT continue processing or mutate that Feishu attempt when called in Gmail mode.
    - `prepare_execution_inputs` in Gmail mode MUST NOT mark that Feishu attempt unresolved or fail;
      it runs a fresh Gmail attempt cleanly!
    """
    from datetime import timezone as _tz

    mdi = _load_module("test_mdi_b6", SCRIPTS_DIR / "market_digest_inputs.py")
    cfg = _make_prepare_config(mdi, tmp_path / "b6")
    mdi._mkdir(cfg.state_root)
    now_hkt = datetime(2026, 12, 1, 9, 0, tzinfo=_tz(timedelta(hours=8)))

    # Seed an incomplete Feishu production attempt with `still_running=True` and a LIVE pid!
    feishu_att = mdi._new_attempt(cfg, "AM", "2026-12-01", now_hkt)
    feishu_att["mail_production_source"] = "feishu_user_only"
    feishu_att["digest"]["spawned"] = True
    feishu_att["digest"]["still_running"] = True
    feishu_att["digest"]["pid"] = os.getpid()  # guaranteed alive!
    mdi._persist(cfg.state_root, feishu_att)

    # 1. `_is_incompatible_incomplete_feishu_attempt` MUST return True in Gmail mode!
    assert (
        mdi._is_incompatible_incomplete_feishu_attempt(
            feishu_att, caller_is_feishu_prod=False
        )
        is True
    )
    # And MUST NOT mutate the Feishu attempt's phase or still_running flag
    assert feishu_att["phase"] == "digest_claimed"
    assert feishu_att["digest"]["still_running"] is True

    # 2. Calling `_resume` directly in Gmail mode MUST refuse without mutating the Feishu attempt!
    never_run = create_autospec(
        mdi.run_json_command,
        side_effect=AssertionError("runner must not be called for incompatible Feishu attempt in _resume"),
    )
    res_resume = mdi._resume(
        cfg,
        cfg.state_root,
        dict(feishu_att),
        never_run,
        lambda *a, **k: {},
    )
    assert res_resume["ok"] is False
    assert res_resume["reason"] == "incompatible_incomplete_feishu_attempt"
    on_disk_after_resume = mdi._load_state_json(
        mdi._attempt_path(cfg.state_root, "AM", "2026-12-01"), mdi.MAX_ATTEMPT_BYTES
    )
    assert on_disk_after_resume is not None
    assert on_disk_after_resume["phase"] == "digest_claimed"
    assert on_disk_after_resume["digest"]["still_running"] is True

    # 3. `prepare_execution_inputs` in Gmail mode ignores the still-running Feishu attempt
    #    and runs a fresh Gmail attempt cleanly!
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

    prep_res = mdi.prepare_execution_inputs(
        cfg,
        "AM",
        str(uuid.uuid4()),
        now=now_hkt,
        runner=_gmail_runner,
        env_builder=lambda *a, **k: {},
    )
    assert prep_res["ok"] is True and prep_res["usable"] is True
