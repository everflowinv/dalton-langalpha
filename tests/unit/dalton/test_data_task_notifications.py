"""Unit tests for Dalton data-task report preparation, artifact safety, authorization, and gateway transport.

Uses synthetic fixtures only and constructs all test doubles with ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import io
import json
import os
from pathlib import Path
import struct
import sys
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4
import zlib

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import psycopg
import pytest

from src.dalton.app.router import router as dalton_router
from src.dalton.data_jobs.batch3_messages import (
    SUPPRESS_OUTBOX,
    adjust_batch3_payload,
    load_deployment_builders,
)
from src.dalton.data_jobs.container_runner import build_path_map
from src.dalton.data_jobs.notification_payloads import (
    DataTaskArtifactError,
    DataTaskArtifactNotFoundError,
    DataTaskNotificationError,
    DataTaskNotificationPrepError,
    _safe_read_contained_regular_file,
    build_data_task_delivery_plan,
    read_validated_run_artifact,
)
from src.dalton.data_jobs.runner_wrapper import (
    SecretRedactor,
    persist_redacted_outbox,
    run_wrapped_command,
)
from src.dalton.data_jobs.scheduler import (
    dispatch_data_task_run_notification,
    dispatch_pending_data_task_notifications,
)
from src.dalton.database import channel_gateway as cg_db
from src.dalton.database import data_task_notifications as dtn_db
from src.dalton.notify import channel_transport as ct_mod
from src.dalton.notify import dispatch as notify_dispatch_mod
from src.dalton.settings import get_dalton_channel_gateway_url
from tests.fakes.notify_sender import post_notify_spec

SERVICE_TOKEN = "t" * 40
T26_JOB_KEY = "us-topbottom-dm-v23"
T27_JOB_KEY = "asia-leverage-crossview-daily"


def _make_synthetic_png(tag: bytes) -> bytes:
    """Build deterministic valid PNG header + synthetic payload bytes."""
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + tag + b"\x00" * 32


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_valid_png_bytes(
    *,
    width: int = 8,
    height: int = 8,
    rgb: tuple[int, int, int] = (20, 90, 180),
) -> bytes:
    """Build a spec-compliant PNG with uncompressed deflate (`level=0`) so equal dimensions have equal byte length."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    raw_scanlines = row * height
    idat = zlib.compress(raw_scanlines, level=0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _make_synthetic_t27_markdown(workspace_prefix: str = "/Users/everflow/.openclaw/workspace") -> str:
    return "\n".join(
        [
            "# 亚洲四地杠杆/拥挤度监控 — 2026-11-09",
            "> 合成测试数据 ｜ 四市场截面",
            "",
            "## 🇨🇳 中国A股 — 上证指数 3400 (+0.5%)",
            "- 融资余额：18,500 亿元",
            "| 指标 | 当前 | 分位 |",
            "| --- | --- | --- |",
            "| 融资买入占比 | 9.2% | 76% |",
            f"IMG:{workspace_prefix}/temp/asia-leverage-crossview/charts/cn_latest.png",
            "",
            "## 🇰🇷 韩国 — KOSPI 2600 (-0.2%)",
            "- 信用融资余额：19.1 万亿韩元",
            f"IMG:{workspace_prefix}/temp/asia-leverage-crossview/charts/kr_latest.png",
            "",
            "## 🇯🇵 日本 — 日经225 39000 (+0.8%)",
            "- 买方信用余额：4.2 万亿日元",
            f"IMG:{workspace_prefix}/temp/asia-leverage-crossview/charts/jp_latest.png",
            "",
            "## 🇹🇼 台湾 — 台湾加权指数 23000 (+0.4%)",
            "- 融资余额：3,120 亿新台币",
            f"IMG:{workspace_prefix}/temp/asia-leverage-crossview/charts/tw_latest.png",
            "",
            "## 口径说明",
            "- 合成口径说明第 1 条",
            "- 合成口径说明第 2 条",
        ]
    )


def _write_synthetic_t27_charts(ws_dir: Path) -> dict[str, bytes]:
    charts_dir = ws_dir / "temp" / "asia-leverage-crossview" / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    by_name: dict[str, bytes] = {}
    for code in ("cn", "kr", "jp", "tw"):
        fname = f"{code}_latest.png"
        data = _make_synthetic_png(f"T27-{code.upper()}-V1".encode("ascii"))
        (charts_dir / fname).write_bytes(data)
        by_name[fname] = data
    return by_name


def test_call_site_signatures_bind_cleanly() -> None:
    """Verify actual function signatures across notification payload, DB, router, scheduler, and retry modules."""
    inspect.signature(build_data_task_delivery_plan).bind(
        run_id=str(uuid4()),
        job_key="sentiment-dashboard-digest",
        raw_outbox={},
        run_artifacts_dir=Path("/tmp"),
    )
    deployment_builders = load_deployment_builders()
    assert deployment_builders is not None
    inspect.signature(deployment_builders.prepare_t27_run_outbox).bind(
        "# Title",
        workspace_dir=Path("/tmp"),
        run_artifacts_dir=Path("/tmp"),
        redactor=SecretRedactor([]),
    )
    inspect.signature(dtn_db.authorize_data_task_notification_plan).bind(
        run_id=str(uuid4()),
        target="feishu:@me",
    )
    inspect.signature(dtn_db.authorize_and_claim_data_task_delivery).bind(
        delivery_key="data_task:k",
        run_id=str(uuid4()),
        target="feishu:@me",
        has_non_empty_text=True,
        total_chunks=1,
    )
    inspect.signature(cg_db.authorize_and_claim_delivery).bind(
        delivery_key="data_task:k",
        kind="data_task",
        run_id=str(uuid4()),
        target="feishu:@me",
        platform="feishu",
        has_non_empty_text=True,
        total_chunks=1,
    )
    inspect.signature(ct_mod.dispatch_data_task_target_via_gateway).bind(
        run_id=str(uuid4()),
        target="feishu:@me",
    )
    inspect.signature(ct_mod.post_data_task_gateway_notify).bind(
        ["feishu:@me"],
        run_id=str(uuid4()),
    )
    inspect.signature(dispatch_data_task_run_notification).bind(
        object(),
        lock_conn=object(),
        run_id=str(uuid4()),
        job_key="softbank-nav-monitor",
    )
    inspect.signature(dispatch_pending_data_task_notifications).bind(
        object(),
        lock_conn=object(),
    )
    inspect.signature(notify_dispatch_mod.retry_failed_notify_deliveries).bind(
        data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
    )


def test_t13_card_schema2_structure_nested_placeholders_and_chat_id_stripping(
    tmp_path: Path,
) -> None:
    """Requirement 2: T13/T52/T54 Card 2.0 JSON is unchanged except placeholder wiring; embedded chat_id is ignored."""
    run_id = str(uuid4())
    run_dir = tmp_path / ".dalton-runs" / run_id
    (run_dir / "images").mkdir(parents=True)

    img_main_bytes = _make_synthetic_png(b"T13-MAIN-CHART")
    img_nested_bytes = _make_synthetic_png(b"T13-PANEL-CHART")
    (run_dir / "images" / "card0_img0.png").write_bytes(img_main_bytes)
    (run_dir / "images" / "card0_img1.png").write_bytes(img_nested_bytes)

    original_card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True, "custom_flag": "keep_me"},
        "header": {
            "title": {"tag": "plain_text", "content": "合成市场情绪日报"},
            "subtitle": {"tag": "plain_text", "content": "窗口：20D"},
            "template": "indigo",
            "text_tag_list": [
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": "每日追踪"},
                    "color": "blue",
                }
            ],
        },
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": [
                {"tag": "markdown", "content": "**一、核心指标**\n\n| 指标 | 数值 |\n|---|---|\n| VIX | 15.2 |"},
                {"tag": "__img__", "path": "/Users/everflow/.openclaw/workspace/temp/main.png"},
                {"tag": "hr"},
                {
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "header": {"title": {"tag": "markdown", "content": "**附图明细**"}},
                    "border": {"color": "grey", "corner_radius": "6px"},
                    "elements": [
                        {"tag": "markdown", "content": "子面板说明"},
                        {"tag": "__img__", "path": "/Users/everflow/.openclaw/workspace/temp/nested.png"},
                    ],
                },
            ],
        },
    }

    raw_outbox = {
        "feishu_cards": [
            {
                "card": copy.deepcopy(original_card),
                "images": [
                    {
                        "placeholder": "/Users/everflow/.openclaw/workspace/temp/main.png",
                        "path": "images/card0_img0.png",
                    },
                    {
                        "placeholder": "/Users/everflow/.openclaw/workspace/temp/nested.png",
                        "path": "images/card0_img1.png",
                    },
                ],
                "chat_id": "oc_untrusted_embedded_chat",
            }
        ]
    }

    from src.dalton.data_jobs.notification_payloads import (
        prepare_run_outbox_image_metadata,
    )

    prepared_outbox = prepare_run_outbox_image_metadata(
        raw_outbox,
        run_artifacts_dir=run_dir,
        job_key="sentiment-dashboard-digest",
    )
    assert prepared_outbox is not None
    assert prepared_outbox["feishu_cards"][0]["card"] == original_card
    assert prepared_outbox["feishu_cards"][0]["images"][0]["size_bytes"] == len(img_main_bytes)
    assert (
        prepared_outbox["feishu_cards"][0]["images"][0]["sha256"]
        == hashlib.sha256(img_main_bytes).hexdigest()
    )
    assert prepared_outbox["feishu_cards"][0]["images"][1]["size_bytes"] == len(img_nested_bytes)
    assert (
        prepared_outbox["feishu_cards"][0]["images"][1]["sha256"]
        == hashlib.sha256(img_nested_bytes).hexdigest()
    )

    plan = build_data_task_delivery_plan(
        run_id=run_id,
        job_key="sentiment-dashboard-digest",
        raw_outbox=prepared_outbox,
        run_artifacts_dir=run_dir,
    )
    assert len(plan.items) == 1
    wire_item = plan.items[0].to_wire_dict(delivery_key=f"data_task:{run_id}:feishu:oc_dest:item:0")

    # Embedded chat_id and local filesystem paths must not appear anywhere in wire item
    serialized_wire = json.dumps(wire_item, ensure_ascii=False)
    assert "oc_untrusted_embedded_chat" not in serialized_wire
    assert "/Users/everflow" not in serialized_wire
    assert "images/card0_img0.png" not in serialized_wire

    # Verify card JSON is identical to original_card except __img__.path normalized to artifact:<id>
    expected_card = copy.deepcopy(original_card)
    expected_card["body"]["elements"][1]["path"] = "artifact:card0-img0"
    expected_card["body"]["elements"][3]["elements"][1]["path"] = "artifact:card0-img1"
    assert wire_item["card"] == expected_card

    assert [img["artifact_id"] for img in wire_item["images"]] == ["card0-img0", "card0-img1"]
    assert wire_item["images"][0]["sha256"] == hashlib.sha256(img_main_bytes).hexdigest()
    assert wire_item["images"][1]["sha256"] == hashlib.sha256(img_nested_bytes).hexdigest()

    # Unresolved __img__ placeholder must be rejected before any send
    broken_outbox = copy.deepcopy(prepared_outbox)
    broken_outbox["feishu_cards"][0]["images"].pop()
    with pytest.raises(DataTaskArtifactError, match="Unresolved __img__ placeholder"):
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key="sentiment-dashboard-digest",
            raw_outbox=broken_outbox,
            run_artifacts_dir=run_dir,
        )


@pytest.mark.asyncio
async def test_t27_card2_rendering_four_chart_snapshot_immutability_and_missing_chart_failure(
    tmp_path: Path,
) -> None:
    """Requirement 3 & 5: T27 captures 4 CN/KR/JP/TW charts in section order, isolates snapshots from later overwrites, and fails explicitly if any chart is missing."""
    ws_dir = tmp_path / "openclaw-data"
    orig_charts = _write_synthetic_t27_charts(ws_dir)
    md_text = _make_synthetic_t27_markdown()

    run_id_prod = str(uuid4())
    run_id_preview = str(uuid4())
    prod_dir = ws_dir / ".dalton-runs" / run_id_prod
    preview_dir = ws_dir / ".dalton-runs" / run_id_preview

    secret_val = "SK-SYNTHETIC-SECRET-TOKEN-999"
    redactor = SecretRedactor([secret_val])
    md_with_secret = md_text + f"\n- 调试备注：{secret_val}"

    prod_outbox = persist_redacted_outbox(
        outbox_path=prod_dir / "outbox.json",
        redactor=redactor,
        job_key=T27_JOB_KEY,
        stdout_text=md_with_secret,
        workspace_dir=ws_dir,
    )
    preview_outbox = persist_redacted_outbox(
        outbox_path=preview_dir / "outbox.json",
        redactor=redactor,
        job_key=T27_JOB_KEY,
        stdout_text=md_with_secret,
        workspace_dir=ws_dir,
    )
    assert prod_outbox is not None and preview_outbox is not None
    # Preview and production preparation produce identical Card 2.0 & digest structures
    assert prod_outbox == preview_outbox
    assert secret_val not in json.dumps(prod_outbox, ensure_ascii=False)
    assert "[REDACTED]" in json.dumps(prod_outbox, ensure_ascii=False)

    card = prod_outbox["feishu_cards"][0]["card"]
    assert card["schema"] == "2.0"
    assert card["header"]["title"]["content"] == "亚洲四地杠杆/拥挤度监控 — 2026-11-09"
    assert card["header"]["subtitle"]["content"] == "合成测试数据 ｜ 四市场截面"
    assert card["header"]["text_tag_list"] == [
        {
            "tag": "text_tag",
            "text": {"tag": "plain_text", "content": "实时监控"},
            "color": "wathet",
        }
    ]

    # Verify element ordering: CN text -> CN img -> hr -> KR text -> KR img -> hr -> JP text -> JP img -> hr -> TW text -> TW img -> hr -> notation
    elems = card["body"]["elements"]
    img_indices = [i for i, el in enumerate(elems) if el.get("tag") == "__img__"]
    assert len(img_indices) == 4
    assert "中国A股" in elems[img_indices[0] - 1]["content"]
    assert "韩国" in elems[img_indices[1] - 1]["content"]
    assert "日本" in elems[img_indices[2] - 1]["content"]
    assert "台湾" in elems[img_indices[3] - 1]["content"]
    assert elems[-1]["tag"] == "markdown"
    assert elems[-1]["text_size"] == "notation"
    assert "口径说明" in elems[-1]["content"]

    # Overwrite source *_latest.png charts on the data volume (simulating a later run)
    charts_dir = ws_dir / "temp" / "asia-leverage-crossview" / "charts"
    for code in ("cn", "kr", "jp", "tw"):
        (charts_dir / f"{code}_latest.png").write_bytes(
            _make_synthetic_png(f"LATER-OVERWRITE-{code}".encode("ascii"))
        )

    # Completed run's delivery plan and artifact bytes must still match the original run's snapshot!
    plan = build_data_task_delivery_plan(
        run_id=run_id_prod,
        job_key=T27_JOB_KEY,
        raw_outbox=prod_outbox,
        run_artifacts_dir=prod_dir,
    )
    for idx, code in enumerate(("cn", "kr", "jp", "tw")):
        art = read_validated_run_artifact(
            run_id=run_id_prod,
            artifact_id=f"card0-img{idx}",
            plan=plan,
            run_artifacts_dir=prod_dir,
        )
        assert art.content == orig_charts[f"{code}_latest.png"]
        assert art.sha256 == hashlib.sha256(orig_charts[f"{code}_latest.png"]).hexdigest()

    # Missing required chart fails preparation explicitly (and wrapper exits non-zero)
    (charts_dir / "jp_latest.png").unlink()
    missing_run_id = str(uuid4())
    err_sink = io.StringIO()
    out_sink = io.StringIO()
    script_file = tmp_path / "emit_t27.py"
    script_file.write_text(
        f"import sys\nsys.stdout.write({md_text!r})\n",
        encoding="utf-8",
    )
    wrap_res = await run_wrapped_command(
        [sys.executable, str(script_file)],
        run_id=missing_run_id,
        job_key=T27_JOB_KEY,
        workdir=str(ws_dir),
        workspace_dir=str(ws_dir),
        secrets_dir=str(tmp_path / "empty_secrets"),
        outbox_tmp_dir=str(tmp_path / "tmp_outbox"),
        stdout_sink=out_sink,
        stderr_sink=err_sink,
    )
    assert wrap_res.exit_code == 1
    assert wrap_res.outbox_payload is None
    assert not (ws_dir / ".dalton-runs" / missing_run_id / "outbox.json").exists()
    assert "jp_latest.png" in wrap_res.redacted_stderr

    # Local Markdown image link syntax is explicitly rejected
    _write_synthetic_t27_charts(ws_dir)
    deployment_builders = load_deployment_builders()
    assert deployment_builders is not None
    md_local_link = md_text + "\n![bad](/tmp/local.png)"
    with pytest.raises(DataTaskNotificationPrepError, match="Local Markdown image links"):
        deployment_builders.prepare_t27_run_outbox(
            md_local_link,
            workspace_dir=ws_dir,
            run_artifacts_dir=ws_dir / ".dalton-runs" / str(uuid4()),
        )


def test_t26_two_ordered_items_size_and_sha256_verification(tmp_path: Path) -> None:
    """Requirement 4 & 5: T26 preserves 2 ordered text+chart items, checks recorded size & SHA256, and ignores embedded target/workspace_media."""
    run_id = str(uuid4())
    other_run_id = str(uuid4())
    run_dir = tmp_path / ".dalton-runs" / run_id
    (run_dir / "attachments").mkdir(parents=True)

    chart0 = _make_synthetic_png(b"T26-TOP20-CHART0")
    chart1 = _make_synthetic_png(b"T26-BOT20-CHART1")
    (run_dir / "attachments" / "0.png").write_bytes(chart0)
    (run_dir / "attachments" / "1.png").write_bytes(chart1)

    # Supply items reversed in JSON array to prove `index` ordering (`0` then `1`)
    raw_outbox = {
        "items": [
            {
                "index": 1,
                "text": "📊 US Bottom 20 DeMark Digest (Synthetic)",
                "media": "attachments/1.png",
                "chart_bytes": len(chart1),
                "chart_sha256": hashlib.sha256(chart1).hexdigest(),
                "workspace_media": f".dalton-runs/{other_run_id}/attachments/1.png",
                "channel": "discord",
                "target": "user:999999999999999999",
            },
            {
                "index": 0,
                "text": "📊 US Top 20 DeMark Digest (Synthetic)",
                "media": "attachments/0.png",
                "chart_bytes": len(chart0),
                "chart_sha256": hashlib.sha256(chart0).hexdigest(),
                "workspace_media": f".dalton-runs/{other_run_id}/attachments/0.png",
                "channel": "discord",
                "target": "user:999999999999999999",
            },
        ]
    }

    plan = build_data_task_delivery_plan(
        run_id=run_id,
        job_key=T26_JOB_KEY,
        raw_outbox=raw_outbox,
        run_artifacts_dir=run_dir,
    )
    assert len(plan.items) == 2
    assert [it.item_index for it in plan.items] == [0, 1]
    assert [it.kind for it in plan.items] == ["text_and_file", "text_and_file"]
    assert "Top 20" in plan.items[0].text
    assert "Bottom 20" in plan.items[1].text

    art0 = read_validated_run_artifact(
        run_id=run_id,
        artifact_id="item0-media0",
        plan=plan,
        run_artifacts_dir=run_dir,
    )
    art1 = read_validated_run_artifact(
        run_id=run_id,
        artifact_id="item1-media0",
        plan=plan,
        run_artifacts_dir=run_dir,
    )
    assert art0.content == chart0
    assert art1.content == chart1

    # Tampering with chart bytes on disk after plan creation is caught by SHA256/size verification
    (run_dir / "attachments" / "1.png").write_bytes(_make_synthetic_png(b"TAMPERED-BYTES!!"))
    with pytest.raises(DataTaskArtifactError) as exc_info:
        read_validated_run_artifact(
            run_id=run_id,
            artifact_id="item1-media0",
            plan=plan,
            run_artifacts_dir=run_dir,
        )
    assert exc_info.value.code in ("artifact_sha256_mismatch", "artifact_size_mismatch")

    # T26 missing second item or missing media is rejected (never text-only substitution)
    single_item_outbox = {"items": [raw_outbox["items"][1]]}
    with pytest.raises(DataTaskNotificationError, match="requires exactly 2"):
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key=T26_JOB_KEY,
            raw_outbox=single_item_outbox,
            run_artifacts_dir=run_dir,
        )


def test_artifact_security_containment_symlinks_urls_oversized_and_router_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement 1 & 5: Symlink traversal, URLs, '..' escape, cross-run access, oversized files, and extra caller fields are rejected."""
    run_id = str(uuid4())
    other_run_id = str(uuid4())
    run_dir = tmp_path / ".dalton-runs" / run_id
    (run_dir / "images").mkdir(parents=True)

    outside_file = tmp_path / "outside_secret.png"
    outside_file.write_bytes(_make_synthetic_png(b"OUTSIDE-SECRET"))

    # 1. Leaf symlink escaping run_dir -> rejected via O_NOFOLLOW
    leaf_link = run_dir / "images" / "escaped_leaf.png"
    leaf_link.symlink_to(outside_file)
    with pytest.raises(DataTaskArtifactError) as sym_exc:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key="softbank-nav-monitor",
            raw_outbox={
                "feishu_cards": [
                    {
                        "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "p0"}]}},
                        "images": [{"placeholder": "p0", "path": "images/escaped_leaf.png"}],
                    }
                ]
            },
            run_artifacts_dir=run_dir,
        )
    assert sym_exc.value.code == "symlink_rejected"

    # 2. Intermediate directory symlink -> rejected via dir_fd O_NOFOLLOW walk
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "chart.png").write_bytes(_make_synthetic_png(b"OUTSIDE-DIR-IMG"))
    (run_dir / "symdir").symlink_to(outside_dir)
    with pytest.raises(DataTaskArtifactError) as dir_sym_exc:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key="softbank-nav-monitor",
            raw_outbox={
                "feishu_cards": [
                    {
                        "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "p0"}]}},
                        "images": [{"placeholder": "p0", "path": "symdir/chart.png"}],
                    }
                ]
            },
            run_artifacts_dir=run_dir,
        )
    assert dir_sym_exc.value.code == "symlink_rejected"

    # 3. Path traversal `..`, absolute path, and URL input -> rejected
    for bad_path, expected_code in (
        ("../outside_secret.png", "path_traversal"),
        (f"../{other_run_id}/images/0.png", "path_traversal"),
        ("https://evil.example/chart.png", "url_rejected"),
        ("file:///etc/passwd", "url_rejected"),
    ):
        with pytest.raises(DataTaskArtifactError) as bad_exc:
            build_data_task_delivery_plan(
                run_id=run_id,
                job_key="softbank-nav-monitor",
                raw_outbox={
                    "feishu_cards": [
                        {
                            "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "p0"}]}},
                            "images": [{"placeholder": "p0", "path": bad_path}],
                        }
                    ]
                },
                run_artifacts_dir=run_dir,
            )
        assert bad_exc.value.code == expected_code

    # 4. Unsupported format (HTML disguised as .png), directory target, missing file, oversized file, & cross-run read rejection
    disguised = run_dir / "images" / "fake.png"
    disguised.write_bytes(b"<!doctype html><html>not an image</html>")
    with pytest.raises(DataTaskArtifactError) as mime_exc:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key="softbank-nav-monitor",
            raw_outbox={
                "feishu_cards": [
                    {
                        "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "p0"}]}},
                        "images": [{"placeholder": "p0", "path": "images/fake.png"}],
                    }
                ]
            },
            run_artifacts_dir=run_dir,
        )
    assert mime_exc.value.code == "unsupported_media_type"

    dir_target = run_dir / "images" / "subdir.png"
    dir_target.mkdir()
    with pytest.raises(DataTaskArtifactError) as dir_target_exc:
        _safe_read_contained_regular_file(run_dir, "images/subdir.png")
    assert dir_target_exc.value.code in ("unsupported_media_type", "symlink_rejected")

    with pytest.raises(DataTaskArtifactError) as missing_exc:
        _safe_read_contained_regular_file(run_dir, "images/does_not_exist.png")
    assert missing_exc.value.code == "artifact_missing"

    oversized_img = run_dir / "images" / "oversized.png"
    oversized_img.write_bytes(_make_synthetic_png(b"BIG" * 64))
    with pytest.raises(DataTaskArtifactError) as over_exc:
        _safe_read_contained_regular_file(run_dir, "images/oversized.png", max_bytes=32)
    assert over_exc.value.code == "artifact_too_large"

    from src.dalton.data_jobs.notification_payloads import (
        prepare_run_outbox_image_metadata,
    )

    valid_img = _make_synthetic_png(b"VALID-IMG")
    (run_dir / "images" / "ok.png").write_bytes(valid_img)
    ok_outbox = prepare_run_outbox_image_metadata(
        {
            "feishu_cards": [
                {
                    "card": {"schema": "2.0", "body": {"elements": [{"tag": "__img__", "path": "p0"}]}},
                    "images": [{"placeholder": "p0", "path": "images/ok.png"}],
                }
            ]
        },
        run_artifacts_dir=run_dir,
        job_key="softbank-nav-monitor",
    )
    ok_plan = build_data_task_delivery_plan(
        run_id=run_id,
        job_key="softbank-nav-monitor",
        raw_outbox=ok_outbox,
        run_artifacts_dir=run_dir,
    )
    with pytest.raises(DataTaskArtifactError) as cross_exc:
        read_validated_run_artifact(
            run_id=other_run_id,
            artifact_id="card0-img0",
            plan=ok_plan,
            run_artifacts_dir=run_dir,
        )
    assert cross_exc.value.code == "cross_run_denied"

    with pytest.raises(DataTaskArtifactNotFoundError):
        read_validated_run_artifact(
            run_id=run_id,
            artifact_id="card9-img9",
            plan=ok_plan,
            run_artifacts_dir=run_dir,
        )

    # 5. TOCTOU protection: replacing validated regular file with a symlink before read_validated_run_artifact
    (run_dir / "images" / "ok.png").unlink()
    (run_dir / "images" / "ok.png").symlink_to(outside_file)
    with pytest.raises(DataTaskArtifactError) as toctou_exc:
        read_validated_run_artifact(
            run_id=run_id,
            artifact_id="card0-img0",
            plan=ok_plan,
            run_artifacts_dir=run_dir,
        )
    assert toctou_exc.value.code == "symlink_rejected"

    # 6. Internal FastAPI router rejects missing/wrong X-Service-Token and arbitrary caller fields
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    app = FastAPI()
    app.include_router(dalton_router)
    client = TestClient(app)

    res_unauth = client.post(
        "/api/v1/dalton/channels/internal/data-task-notifications/plan",
        json={"run_id": run_id, "target": "feishu:@me"},
    )
    assert res_unauth.status_code in (401, 403)

    for forbidden_field, forbidden_val in (
        ("card", {"schema": "2.0"}),
        ("files", ["/etc/passwd"]),
        ("url", "https://evil.example"),
        ("user_id", "admin-override"),
        ("succeeded", True),
    ):
        res_extra = client.post(
            "/api/v1/dalton/channels/internal/data-task-notifications/plan",
            headers={"X-Service-Token": SERVICE_TOKEN},
            json={"run_id": run_id, "target": "feishu:@me", forbidden_field: forbidden_val},
        )
        assert res_extra.status_code == 422


@pytest.mark.asyncio
async def test_gateway_transport_and_wrapping_layers_preserve_uncertain_state_and_non_data_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement 6, 7 & 9: Pre-send failure is retryable; post-send timeout stays uncertain (never converted to failed); non-data notifications retain bridge transport."""
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")

    run_id = str(uuid4())
    target = "feishu:chat:oc_synth_group"

    # 1. ConnectError -> definite failed (retryable)
    def _connect_err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_connect_err_handler)) as client_conn_err:
        res_conn_err = await ct_mod.dispatch_data_task_target_via_gateway(
            run_id=run_id,
            target=target,
            http_client=client_conn_err,
        )
    assert res_conn_err["status"] == "failed"
    assert res_conn_err["uncertain"] is False

    # 2. ReadTimeout after request sent -> uncertain ("unknown"), never "failed"
    sent_wire_bodies: list[dict[str, Any]] = []

    def _read_timeout_handler(request: httpx.Request) -> httpx.Response:
        sent_wire_bodies.append(json.loads(request.content.decode("utf-8")))
        raise httpx.ReadTimeout("Gateway timed out after request sent", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_read_timeout_handler)) as client_timeout:
        res_timeout = await ct_mod.post_data_task_gateway_notify(
            [target],
            text="IGNORED_CALLER_TEXT",
            card={"schema": "2.0", "ignored": True},
            run_id=run_id,
            http_client=client_timeout,
        )
    # Wire request carries ONLY run_id and target
    assert sent_wire_bodies == [{"run_id": run_id, "target": target}]
    assert res_timeout["status"] == "unknown"
    assert res_timeout["uncertain"] is True

    # 3. Wrapping scheduler dispatch_data_task_run_notification keeps uncertain target as `pending` (`delivery_uncertain`), NEVER `failed`
    path_map = build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b")
    art_dir = path_map.backend_run_artifacts_dir(run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "outbox.json").write_text(
        json.dumps({"feishu_message": "Synthetic digest"}),
        encoding="utf-8",
    )

    import src.dalton.access_tiers as access_tiers_mod
    import src.dalton.data_jobs.scheduler as sched_mod

    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id",
        create_autospec(access_tiers_mod.get_primary_admin_user_id, return_value="pm-synth-1"),
    )

    marked_calls: list[dict[str, Any]] = []

    async def _fake_mark(
        execution_id: str,
        channel: str,
        tgt: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> bool:
        _ = (expected_updated_at, exclude_uncertain_data_task)
        marked_calls.append(
            {
                "execution_id": execution_id,
                "channel": channel,
                "target": tgt,
                "status": status,
                "error_code": error_code,
                "reason": reason,
                "expected_status": expected_status,
                "expected_attempt_count": expected_attempt_count,
            }
        )
        return True

    mark_double = create_autospec(notify_dispatch_mod.mark_target_delivery, side_effect=_fake_mark)
    claim_double = create_autospec(notify_dispatch_mod.claim_target_delivery, return_value=True)
    eval_double = create_autospec(
        notify_dispatch_mod.evaluate_user_notify_eligibility,
        return_value=(True, None, [target]),
    )
    fetch_double = create_autospec(notify_dispatch_mod.fetch_execution_deliveries, return_value=[])

    async def _fake_gateway_unknown(
        targets: Any,
        text: str = "",
        card: dict[str, Any] | None = None,
        *,
        images: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
        gateway_url: str | None = None,
        service_token: str | None = None,
        timeout_s: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        _ = (text, card, images, run_id, gateway_url, service_token, timeout_s, http_client)
        return {
            "ok": False,
            "status": "unknown",
            "uncertain": True,
            "status_code": 200,
            "error_code": "in_flight",
            "results": [{"target": targets[0], "ok": False, "status": "unknown", "uncertain": True, "error_code": "in_flight"}],
        }

    monkeypatch.setattr(
        sched_mod,
        "post_data_task_gateway_notify",
        create_autospec(ct_mod.post_data_task_gateway_notify, side_effect=_fake_gateway_unknown),
    )

    from contextlib import asynccontextmanager
    import psycopg

    cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    cursor.fetchone.return_value = (1,)
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.closed = False

    @asynccontextmanager
    async def _cur_cm(*args: Any, **kwargs: Any):
        yield cursor

    @asynccontextmanager
    async def _tx_cm(*args: Any, **kwargs: Any):
        yield

    conn.cursor.side_effect = _cur_cm
    conn.transaction.side_effect = _tx_cm

    terminal = await sched_mod.dispatch_data_task_run_notification(
        conn,
        lock_conn=conn,
        run_id=run_id,
        job_key="megacap-relative-signal-monitor",
        path_map=path_map,
        evaluate_eligibility_fn=eval_double,
        claim_target_fn=claim_double,
        post_notify_fn=sched_mod.post_data_task_gateway_notify,
        mark_target_fn=mark_double,
        fetch_deliveries_fn=fetch_double,
    )
    assert terminal == "pending_dispatch"
    assert len(marked_calls) == 1
    assert marked_calls[0]["status"] == "pending"
    assert marked_calls[0]["error_code"] == "in_flight"

    # 4. Non-data notification (`on_automation_settled`) uses its injected sender and never uses data-task transport
    data_task_gw_spy = create_autospec(notify_dispatch_mod.post_data_task_gateway_notify)
    monkeypatch.setattr(notify_dispatch_mod, "post_data_task_gateway_notify", data_task_gw_spy)

    bridge_double = create_autospec(
        post_notify_spec,
        return_value={"ok": True, "status_code": 200, "results": [{"target": target, "ok": True}]},
    )
    settled_ok = await notify_dispatch_mod.on_automation_settled(
        automation={
            "automation_id": str(uuid4()),
            "user_id": "pm-synth-1",
            "name": "dalton-nvda-earn-2026q3-t0",
            "metadata": {"dalton_kind": "earnings_t0", "ticker": "NVDA"},
        },
        execution_id=str(uuid4()),
        final_text="## 结论\n合成财报点评",
        resolve_enabled_fn=create_autospec(notify_dispatch_mod.resolve_dalton_notify_enabled, return_value=True),
        resolve_overrides_fn=create_autospec(notify_dispatch_mod.resolve_dalton_notify_overrides, return_value={}),
        resolve_targets_fn=create_autospec(notify_dispatch_mod.resolve_dalton_notify_targets, return_value=[]),
        resolve_routes_fn=create_autospec(
            notify_dispatch_mod.resolve_dalton_notify_routes,
            return_value={"earnings_t0": [target]},
        ),
        is_admin_fn=create_autospec(notify_dispatch_mod._default_notify_admin, return_value=True),
        get_verdict_fn=create_autospec(notify_dispatch_mod.get_verdict_for_execution, return_value=None),
        claim_target_fn=create_autospec(notify_dispatch_mod.claim_target_delivery, return_value=True),
        mark_target_fn=create_autospec(notify_dispatch_mod.mark_target_delivery, return_value=True),
        post_notify_fn=bridge_double,
        frontend_url_fn=lambda: "",
    )
    assert settled_ok is True
    bridge_double.assert_awaited_once()
    assert bridge_double.await_args.args[0] == [target]
    data_task_gw_spy.assert_not_awaited()


def test_channel_gateway_url_container_to_host_loopback_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify backend container rewrites loopback CHANNEL_GATEWAY_URL to HOST_IP while host tests keep 127.0.0.1."""
    import src.dalton.settings as settings_mod

    orig_exists = os.path.exists
    monkeypatch.setenv("CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")
    monkeypatch.setattr(settings_mod, "HOST_IP", "host.docker.internal")

    monkeypatch.setattr(
        settings_mod.os.path,
        "exists",
        create_autospec(orig_exists, side_effect=lambda p: p == "/.dockerenv"),
    )
    assert get_dalton_channel_gateway_url() == "http://host.docker.internal:8962"

    monkeypatch.setattr(
        settings_mod.os.path,
        "exists",
        create_autospec(orig_exists, return_value=False),
    )
    assert get_dalton_channel_gateway_url() == "http://127.0.0.1:8962"


@pytest.mark.asyncio
async def test_group_authorization_succeeds_without_personal_identity_while_dm_stays_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Administrator group report succeeds without `dalton_channel_identities`, omitting `owner_platform_user_id`, while personal DM without binding fails `not_linked`."""
    from contextlib import asynccontextmanager
    import psycopg

    run_id = str(uuid4())
    pm_uid = "pm-unbound-synth"
    group_target = "feishu:chat:oc_synth_admin_group"

    path_map = build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b")
    rdir = path_map.backend_run_artifacts_dir(run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "outbox.json").write_text(
        json.dumps({"feishu_message": "Synthetic group report"}),
        encoding="utf-8",
    )

    executed_sql: list[str] = []

    async def _sql_handler(sql: str, params: Any = None) -> None:
        _ = params
        norm = " ".join(sql.split())
        executed_sql.append(norm)
        if "FROM dalton_data_task_runs r" in norm:
            cursor.fetchone.return_value = {
                "run_id": run_id,
                "job_key": "megacap-relative-signal-monitor",
                "status": "succeeded",
                "notify_status": "pending_dispatch",
                "outbox_payload": None,
                "log_tail": None,
                "def_job_key": "megacap-relative-signal-monitor",
                "task_enabled": True,
                "task_notify_enabled": True,
            }
        elif "FROM dalton_channel_identities" in norm:
            cursor.fetchone.return_value = None
        elif "FROM dalton_channel_deliveries WHERE delivery_key = ANY" in norm:
            cursor.fetchall.return_value = []
        else:
            cursor.fetchone.return_value = None

    cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    cursor.execute.side_effect = _sql_handler
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.closed = False

    @asynccontextmanager
    async def _cur_cm(*args: Any, **kwargs: Any):
        yield cursor

    conn.cursor.side_effect = _cur_cm

    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("DALTON_PM_USER_IDS", pm_uid)
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={pm_uid: "admin"},
        holder_user_id=pm_uid,
        patch_members_db=False,
    )
    monkeypatch.setattr(
        dtn_db,
        "evaluate_user_notify_eligibility",
        create_autospec(
            dtn_db.evaluate_user_notify_eligibility,
            return_value=(True, None, [group_target, "feishu:user:ou_unlinked_legacy"]),
        ),
    )
    monkeypatch.setattr(
        dtn_db,
        "_verify_group_target_deliverable",
        create_autospec(
            dtn_db._verify_group_target_deliverable,
            return_value=(True, None, "Synth Admin Group"),
        ),
    )

    # 1. Group target succeeds with ZERO `dalton_channel_identities` queries and omits `owner_platform_user_id`
    grp_plan = await dtn_db.authorize_data_task_notification_plan(
        run_id=run_id,
        target=group_target,
        path_map=path_map,
        conn=conn,
    )
    assert grp_plan["authorized"] is True
    assert grp_plan["owner_user_id"] == pm_uid
    assert "owner_platform_user_id" not in grp_plan
    assert grp_plan["target_kind"] == "group"
    assert grp_plan["canonical_target_address"] == "feishu:oc_synth_admin_group"
    assert grp_plan["recipient_id"] == "oc_synth_admin_group"
    assert grp_plan["items"][0]["delivery_key"] == (
        f"data_task:{run_id}:feishu:oc_synth_admin_group:item:0"
    )
    assert not any("dalton_channel_identities" in q for q in executed_sql)

    # 2. Personal DM target for the same unbound administrator is still denied with `not_linked`
    dm_plan = await dtn_db.authorize_data_task_notification_plan(
        run_id=run_id,
        target="feishu:user:ou_unlinked_legacy",
        path_map=path_map,
        conn=conn,
    )
    assert dm_plan["authorized"] is False
    assert dm_plan["code"] == "not_linked"
    assert any("dalton_channel_identities" in q for q in executed_sql)


def test_dedicated_feishu_vault_credentials_endpoint_and_log_redaction(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Compatibility Feishu startup endpoint enforces service auth, rejects caller overrides, sets no-store, and never logs secret values."""
    import logging

    from src.dalton.deployment_credentials.snapshot import (
        build_snapshot,
        reset_active_snapshot_for_test,
        set_active_snapshot,
    )
    from src.server.services.setup_settings import environment as setup_env

    synth_app_id = "cli_synth_vault_app_9001"
    synth_app_secret = "sec_synth_vault_secret_never_logged_9001"

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.delenv("DALTON_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("DALTON_FEISHU_APP_SECRET", raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})
    reset_active_snapshot_for_test()

    app = FastAPI()
    app.include_router(dalton_router)
    client = TestClient(app)
    endpoint = "/api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials"

    try:
        set_active_snapshot(
            build_snapshot(
                1,
                {
                    "DALTON_FEISHU_APP_ID": synth_app_id,
                    "DALTON_FEISHU_APP_SECRET": synth_app_secret,
                    "UNREQUESTED_EXTRA_KEY": "should_never_be_returned",
                },
            )
        )

        # 1. Invalid or missing service token -> 401/403
        assert client.post(endpoint, json={}).status_code in (401, 403)
        assert (
            client.post(endpoint, headers={"X-Service-Token": "wrong"}, json={}).status_code
            in (401, 403)
        )

        # 2. Caller-supplied query params, X-User-Id header, or body fields (`user_id`, `names`) -> rejected
        assert (
            client.post(
                f"{endpoint}?user_id=other_user",
                headers={"X-Service-Token": SERVICE_TOKEN},
                json={},
            ).status_code
            == 400
        )
        assert (
            client.post(
                endpoint,
                headers={"X-Service-Token": SERVICE_TOKEN, "X-User-Id": "other_user"},
                json={},
            ).status_code
            == 400
        )
        for bad_body in (
            {"user_id": "other_user"},
            {"names": ["DALTON_FEISHU_APP_ID", "OTHER_SECRET"]},
        ):
            assert (
                client.post(
                    endpoint,
                    headers={"X-Service-Token": SERVICE_TOKEN},
                    json=bad_body,
                ).status_code
                == 422
            )

        # 3. Valid empty-body request returns strictly the 2 keys with `Cache-Control: no-store`
        with caplog.at_level(logging.DEBUG):
            ok_res = client.post(
                endpoint,
                headers={"X-Service-Token": SERVICE_TOKEN},
                json={},
            )
        assert ok_res.status_code == 200
        assert ok_res.headers.get("cache-control") == "no-store"
        assert ok_res.json() == {
            "credentials": {
                "DALTON_FEISHU_APP_ID": synth_app_id,
                "DALTON_FEISHU_APP_SECRET": synth_app_secret,
            }
        }
        assert synth_app_secret not in caplog.text

        # 4. Missing sibling credential returns 503 naming only the missing key, never returning partial values
        set_active_snapshot(build_snapshot(2, {"DALTON_FEISHU_APP_ID": synth_app_id}))
        with caplog.at_level(logging.DEBUG):
            miss_res = client.post(
                endpoint,
                headers={"X-Service-Token": SERVICE_TOKEN},
                json={},
            )
        assert miss_res.status_code == 503
        assert miss_res.headers.get("cache-control") == "no-store"
        assert miss_res.json()["code"] == "saved_credentials_missing"
        assert miss_res.json()["missing"] == ["DALTON_FEISHU_APP_SECRET"]
        assert synth_app_id not in miss_res.text
        assert synth_app_id not in caplog.text

        # 5. Unset credentials return 503 vault_credentials_missing (backward-compatible code for legacy gateways)
        set_active_snapshot(build_snapshot(3, {}))
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            unset_res = client.post(
                endpoint,
                headers={"X-Service-Token": SERVICE_TOKEN},
                json={},
            )
        assert unset_res.status_code == 503
        assert unset_res.json()["code"] == "vault_credentials_missing"
        assert unset_res.json()["missing"] == [
            "DALTON_FEISHU_APP_ID",
            "DALTON_FEISHU_APP_SECRET",
        ]
        assert synth_app_secret not in unset_res.text
        assert synth_app_secret not in caplog.text
    finally:
        reset_active_snapshot_for_test()


def test_launchd_template_contains_no_plaintext_feishu_or_service_secrets() -> None:
    """LaunchAgent plist template uses Vault credential source and owner-only env file, storing no plaintext credentials."""
    import plistlib

    project_root = Path(__file__).resolve().parents[3]
    plist_path = (
        project_root
        / "scripts"
        / "dalton"
        / "launchd"
        / "com.dalton.channel-gateway.plist.template"
    )
    raw_bytes = plist_path.read_bytes()
    parsed = plistlib.loads(raw_bytes)
    env_vars = parsed["EnvironmentVariables"]

    assert env_vars["GATEWAY_HOST"] == "127.0.0.1"
    assert env_vars["DALTON_FEISHU_CREDENTIAL_SOURCE"] == "deployment"
    assert env_vars["DALTON_CHANNEL_GATEWAY_ENV_FILE"] == (
        "__HOME__/.config/dalton/channel-gateway.env"
    )
    # Step 3b removes B5 switches/URLs from the template (driven by backend capabilities / web UI) and keeps secrets out.
    for forbidden_key in (
        "DALTON_FEISHU_APP_ID",
        "DALTON_FEISHU_APP_SECRET",
        "DALTON_DISCORD_BOT_TOKEN",
        "INTERNAL_SERVICE_TOKEN",
        "WEB_BASE_URL",
        "DALTON_FEISHU_ENABLED",
        "DALTON_DISCORD_ENABLED",
        "DALTON_WEIXIN_ENABLED",
        "DALTON_COLLEAGUE_DISPATCH_ENABLED",
    ):
        assert forbidden_key not in env_vars


def test_artifact_fifo_rejected_promptly_without_blocking_in_isolated_subprocess() -> None:
    """Writerless FIFO artifact leaf is rejected immediately via nonblocking open + fstat without stalling."""
    import shutil
    import subprocess
    import tempfile

    project_root = Path(__file__).resolve().parents[3]
    tmp_dir = Path(tempfile.mkdtemp(prefix="dalton-fifo-reg-")).resolve()
    proc: subprocess.Popen[str] | None = None
    try:
        images_dir = tmp_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        fifo_path = images_dir / "chart.png"
        os.mkfifo(fifo_path)

        child_script = "\n".join(
            [
                "import json, signal",
                "from pathlib import Path",
                "from uuid import uuid4",
                "from src.dalton.data_jobs.notification_payloads import (",
                "    DataTaskArtifactError,",
                "    _safe_read_contained_regular_file,",
                "    build_data_task_delivery_plan,",
                ")",
                "signal.alarm(3)",
                f"root = Path({str(tmp_dir)!r})",
                "direct_code = None",
                "try:",
                "    _safe_read_contained_regular_file(root, 'images/chart.png')",
                "except DataTaskArtifactError as exc:",
                "    direct_code = exc.code",
                "plan_code = None",
                "try:",
                "    build_data_task_delivery_plan(",
                "        run_id=str(uuid4()),",
                "        job_key='softbank-nav-monitor',",
                "        raw_outbox={",
                "            'feishu_cards': [{",
                "                'card': {'schema': '2.0', 'body': {'elements': [{'tag': '__img__', 'path': 'p0'}]}},",
                "                'images': [{'placeholder': 'p0', 'path': 'images/chart.png'}],",
                "            }]",
                "        },",
                "        run_artifacts_dir=root,",
                "    )",
                "except DataTaskArtifactError as exc:",
                "    plan_code = exc.code",
                "signal.alarm(0)",
                "print(json.dumps({'direct_code': direct_code, 'plan_code': plan_code}), flush=True)",
            ]
        )

        proc = subprocess.Popen(
            [sys.executable, "-c", child_script],
            cwd=project_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            stdout_text, stderr_text = proc.communicate(timeout=15.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5.0)
            pytest.fail(
                "FIFO child did not finish within the 15s process timeout"
            )

        assert proc.returncode == 0, f"Child subprocess failed: {stderr_text}"
        result = json.loads(stdout_text.strip().splitlines()[-1])
        assert result == {
            "direct_code": "unsupported_media_type",
            "plan_code": "unsupported_media_type",
        }
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        shutil.rmtree(tmp_dir, ignore_errors=True)
    assert not tmp_dir.exists()


# ---------------------------------------------------------------------------
# Descriptor-Based Snapshot/Outbox Creation & Metadata Precedence
# ---------------------------------------------------------------------------


def test_snapshot_and_outbox_writer_reject_temp_and_destination_symlinks_without_touching_external_files(
    tmp_path: Path,
) -> None:
    """§1 & §2 (1, 2): Dangling or existing temp-file symlinks and destination symlinks are refused safely."""
    from src.dalton.data_jobs.notification_payloads import _atomic_write_snapshot_file
    from src.dalton.data_jobs.runner_wrapper import atomic_write_json, atomic_write_text
    from src.dalton.data_jobs.safe_fs import SafeFsError, safe_atomic_write_bytes

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    run_id = str(uuid4())
    run_dir = path_map.backend_run_artifacts_dir(run_id)
    images_dir = run_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    outside_dir = tmp_path / "outside_sensitive"
    outside_dir.mkdir(parents=True, exist_ok=True)
    dangling_outside = outside_dir / "must_never_be_created.bin"
    existing_outside = outside_dir / "must_never_be_modified.bin"
    existing_outside.write_bytes(b"ORIGINAL-EXTERNAL-CONTENT")

    pid = os.getpid()

    # 1a. Legacy predictable temp symlink names AND forced exact random-token collision on dangling symlink
    os.symlink(dangling_outside, images_dir / f".chart.png.tmp.{pid}")
    os.symlink(dangling_outside, run_dir / f".tmp.outbox.json.{pid}")
    os.symlink(dangling_outside, images_dir / f".tmp.chart.png.{pid}.forceddangling")

    with pytest.raises(SafeFsError) as exc_dangling_collision:
        safe_atomic_write_bytes(
            path_map.backend_data_root,
            (".dalton-runs", run_id, "images", "chart.png"),
            b"snapshot-bytes",
            _token_supplier=lambda: "forceddangling",
        )
    assert exc_dangling_collision.value.code == "temp_create_collision"
    assert not dangling_outside.exists()
    assert not (images_dir / "chart.png").exists()

    # Normal random token bypasses legacy `.chart.png.tmp.<pid>` and `.tmp.outbox.json.<pid>` symlinks safely
    written_snap = _atomic_write_snapshot_file(
        run_dir,
        "images/chart.png",
        b"clean-snapshot",
        anchor_dir=path_map.backend_data_root,
    )
    assert written_snap.is_file() and not written_snap.is_symlink()
    assert written_snap.read_bytes() == b"clean-snapshot"
    assert not dangling_outside.exists()

    atomic_write_json(
        run_dir / "outbox.json",
        {"ok": True, "label": "中文测试"},
        anchor_dir=path_map.backend_data_root,
    )
    assert (run_dir / "outbox.json").is_file() and not (run_dir / "outbox.json").is_symlink()
    assert not dangling_outside.exists()

    # 1b. Forced temp collision against symlink pointing to an EXISTING external file
    os.symlink(existing_outside, images_dir / f".tmp.other.png.{pid}.forcedexisting")
    with pytest.raises(SafeFsError) as exc_existing_collision:
        safe_atomic_write_bytes(
            path_map.backend_data_root,
            (".dalton-runs", run_id, "images", "other.png"),
            b"overwrite-attempt",
            _token_supplier=lambda: "forcedexisting",
        )
    assert exc_existing_collision.value.code == "temp_create_collision"
    assert existing_outside.read_bytes() == b"ORIGINAL-EXTERNAL-CONTENT"
    assert not (images_dir / "other.png").exists()

    # 2a. Destination is a dangling symlink -> refused, external target never created, output stays untouched symlink
    dest_dangling_snap = images_dir / "dest_dangling.png"
    os.symlink(dangling_outside, dest_dangling_snap)
    with pytest.raises(DataTaskNotificationPrepError) as exc_dest_dangling:
        _atomic_write_snapshot_file(
            run_dir,
            "images/dest_dangling.png",
            b"blocked",
            anchor_dir=path_map.backend_data_root,
        )
    assert exc_dest_dangling.value.code == "symlink_rejected"
    assert not dangling_outside.exists()
    assert dest_dangling_snap.is_symlink()

    # 2b. Destination is a symlink to an existing external file -> refused on both snapshot & outbox writers
    dest_existing_snap = images_dir / "dest_existing.png"
    os.symlink(existing_outside, dest_existing_snap)
    with pytest.raises(DataTaskNotificationPrepError) as exc_dest_existing:
        _atomic_write_snapshot_file(
            run_dir,
            "images/dest_existing.png",
            b"blocked",
            anchor_dir=path_map.backend_data_root,
        )
    assert exc_dest_existing.value.code == "symlink_rejected"
    assert existing_outside.read_bytes() == b"ORIGINAL-EXTERNAL-CONTENT"

    dest_outbox_symlink = run_dir / "symlink_outbox.json"
    os.symlink(existing_outside, dest_outbox_symlink)
    with pytest.raises(SafeFsError) as exc_outbox_dest:
        atomic_write_json(
            dest_outbox_symlink,
            {"blocked": True},
            anchor_dir=path_map.backend_data_root,
        )
    assert exc_outbox_dest.value.code == "symlink_rejected"
    with pytest.raises(SafeFsError):
        atomic_write_text(
            dest_outbox_symlink,
            "blocked",
            anchor_dir=path_map.backend_data_root,
        )
    assert existing_outside.read_bytes() == b"ORIGINAL-EXTERNAL-CONTENT"


def test_snapshot_writer_rejects_run_root_symlinks_and_deterministic_directory_replacement(
    tmp_path: Path,
) -> None:
    """§1 & §2 (3): Symlink components and mid-operation directory swaps cannot redirect writes outside."""
    from src.dalton.data_jobs.notification_payloads import _atomic_write_snapshot_file
    from src.dalton.data_jobs.safe_fs import SafeFsError, safe_atomic_write_bytes

    outside_dir = tmp_path / "outside_redirect"
    outside_dir.mkdir(parents=True, exist_ok=True)

    # 1. Symlink at `.dalton-runs`, `<run_id>`, or `images` is rejected; configured storage-root symlink is allowed
    real_storage = tmp_path / "real_var_storage"
    real_storage.mkdir(parents=True, exist_ok=True)
    configured_root_symlink = tmp_path / "mac_like_var_link"
    os.symlink(real_storage, configured_root_symlink)

    ok_run_id = str(uuid4())
    ok_file = _atomic_write_snapshot_file(
        configured_root_symlink / ".dalton-runs" / ok_run_id,
        "images/0_cn_latest.png",
        _make_synthetic_png(b"MAC-ROOT"),
        anchor_dir=configured_root_symlink,
    )
    assert ok_file.is_file() and not ok_file.is_symlink()

    symlink_run_id = str(uuid4())
    os.symlink(outside_dir, real_storage / ".dalton-runs" / symlink_run_id)
    with pytest.raises(DataTaskNotificationPrepError) as exc_run_sym:
        _atomic_write_snapshot_file(
            configured_root_symlink / ".dalton-runs" / symlink_run_id,
            "images/0_cn_latest.png",
            b"must-not-write",
            anchor_dir=configured_root_symlink,
        )
    assert exc_run_sym.value.code == "symlink_rejected"
    assert list(outside_dir.iterdir()) == []

    # 2. Deterministic directory swap AFTER directory verification, BEFORE temp creation
    swap1_run = real_storage / ".dalton-runs" / str(uuid4())
    (swap1_run / "images").mkdir(parents=True, exist_ok=True)
    swap1_called = False

    def _swap_after_verify() -> None:
        nonlocal swap1_called
        swap1_called = True
        moved = swap1_run / "images_moved_1"
        os.rename(swap1_run / "images", moved)
        os.symlink(outside_dir, swap1_run / "images")

    with pytest.raises(SafeFsError) as exc_swap1:
        safe_atomic_write_bytes(
            configured_root_symlink,
            (".dalton-runs", swap1_run.name, "images", "chart.png"),
            b"swap-before-open",
            anchor_dir=configured_root_symlink,
            _on_dir_verified=_swap_after_verify,
        )
    assert swap1_called is True
    assert exc_swap1.value.code in ("directory_changed", "symlink_rejected")
    assert list(outside_dir.iterdir()) == []
    assert list((swap1_run / "images_moved_1").iterdir()) == []

    # 3. Deterministic directory swap AFTER temp write/fsync, BEFORE atomic replace
    swap2_run = real_storage / ".dalton-runs" / str(uuid4())
    (swap2_run / "images").mkdir(parents=True, exist_ok=True)
    swap2_called = False

    def _swap_before_publish() -> None:
        nonlocal swap2_called
        swap2_called = True
        moved = swap2_run / "images_moved_2"
        os.rename(swap2_run / "images", moved)
        os.symlink(outside_dir, swap2_run / "images")

    with pytest.raises(SafeFsError) as exc_swap2:
        safe_atomic_write_bytes(
            configured_root_symlink,
            (".dalton-runs", swap2_run.name, "images", "chart.png"),
            b"swap-before-replace",
            anchor_dir=configured_root_symlink,
            _on_before_publish=_swap_before_publish,
        )
    assert swap2_called is True
    assert exc_swap2.value.code in ("directory_changed", "symlink_rejected")
    assert list(outside_dir.iterdir()) == []
    # Temp file created inside the verified descriptor was cleaned up via `dir_fd`
    assert list((swap2_run / "images_moved_2").iterdir()) == []


def test_concurrent_snapshot_writes_and_failure_cleanup_close_descriptors_and_preserve_existing_files(
    tmp_path: Path,
) -> None:
    """§2 (4, 5, 6): Concurrent writers isolate temp files; failures close fds and preserve existing files."""
    from concurrent.futures import ThreadPoolExecutor
    import errno
    import threading

    from src.dalton.data_jobs.safe_fs import safe_atomic_write_bytes

    data_root = tmp_path / "data_root"
    run_id = str(uuid4())
    rel_parts = (".dalton-runs", run_id, "images", "concurrent.png")
    images_dir = data_root / ".dalton-runs" / run_id / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    # 1. Concurrent invocations targeting the same basename use distinct `.tmp.*` files
    payload_a = _make_synthetic_png(b"CONCURRENT-A-" * 64)
    payload_b = _make_synthetic_png(b"CONCURRENT-B-" * 64)
    barrier = threading.Barrier(2, timeout=3.0)
    observed_temp_snapshots: list[list[str]] = []
    lock = threading.Lock()

    def _sync_before_publish() -> None:
        with lock:
            observed_temp_snapshots.append(
                sorted(p.name for p in images_dir.iterdir() if p.name.startswith(".tmp."))
            )
        barrier.wait()

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(
            safe_atomic_write_bytes,
            data_root,
            rel_parts,
            payload_a,
            _on_before_publish=_sync_before_publish,
        )
        fut_b = pool.submit(
            safe_atomic_write_bytes,
            data_root,
            rel_parts,
            payload_b,
            _on_before_publish=_sync_before_publish,
        )
        fut_a.result(timeout=5.0)
        fut_b.result(timeout=5.0)

    assert any(len(names) == 2 for names in observed_temp_snapshots)
    final_file = images_dir / "concurrent.png"
    assert final_file.is_file() and not final_file.is_symlink()
    assert final_file.read_bytes() in (payload_a, payload_b)
    assert [p.name for p in images_dir.iterdir() if p.name.startswith(".tmp.")] == []

    # 2. Partial-write chunk loop succeeds cleanly when `os.write` writes short chunks
    chunked_payload = b"0123456789abcdef" * 128

    def _short_writer(fd: int, view: memoryview) -> int:
        return os.write(fd, view[:17])

    safe_atomic_write_bytes(
        data_root,
        (".dalton-runs", run_id, "images", "chunked.png"),
        chunked_payload,
        _write_chunk_fn=_short_writer,
    )
    assert (images_dir / "chunked.png").read_bytes() == chunked_payload

    # 3. Failure during writing closes temp fd, removes only its own temp file, and preserves prior output + unrelated temp
    unrelated_entry = images_dir / ".tmp.chunked.png.other_worker"
    unrelated_entry.write_bytes(b"KEEP-OTHER-WORKER-TEMP")
    captured_write_fds: list[int] = []

    def _failing_writer(fd: int, view: memoryview) -> int:
        if not captured_write_fds:
            captured_write_fds.append(fd)
            return os.write(fd, view[:8])
        raise OSError(errno.ENOSPC, "synthetic disk full")

    with pytest.raises(OSError):
        safe_atomic_write_bytes(
            data_root,
            (".dalton-runs", run_id, "images", "chunked.png"),
            b"partial-should-never-publish" * 10,
            _write_chunk_fn=_failing_writer,
        )

    assert len(captured_write_fds) == 1
    with pytest.raises(OSError) as exc_closed_fd:
        os.fstat(captured_write_fds[0])
    assert exc_closed_fd.value.errno == errno.EBADF
    assert (images_dir / "chunked.png").read_bytes() == chunked_payload
    assert unrelated_entry.read_bytes() == b"KEEP-OTHER-WORKER-TEMP"
    assert [
        p.name
        for p in images_dir.iterdir()
        if p.name.startswith(".tmp.") and p.name != unrelated_entry.name
    ] == []

    # 4. Failure during publication leaves existing valid output and unrelated entry intact
    with pytest.raises(RuntimeError, match="abort-before-replace"):
        safe_atomic_write_bytes(
            data_root,
            (".dalton-runs", run_id, "images", "chunked.png"),
            b"aborted-publish",
            _on_before_publish=lambda: (_ for _ in ()).throw(RuntimeError("abort-before-replace")),
        )
    assert (images_dir / "chunked.png").read_bytes() == chunked_payload
    assert unrelated_entry.read_bytes() == b"KEEP-OTHER-WORKER-TEMP"
    assert [
        p.name
        for p in images_dir.iterdir()
        if p.name.startswith(".tmp.") and p.name != unrelated_entry.name
    ] == []


@pytest.mark.asyncio
async def test_t27_scheduler_execution_publishes_safe_outbox_and_preserves_four_market_digests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§1 & §2 (6): T27 preparation + scheduler `outbox.json` publication preserve CN/KR/JP/TW order and digests."""
    from datetime import datetime, timezone

    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        DataTaskDockerClient,
    )

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    charts_dir = path_map.backend_data_root / "temp" / "asia-leverage-crossview" / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)
    expected_market_bytes: list[tuple[str, bytes, str]] = []
    for idx, code in enumerate(("cn", "kr", "jp", "tw")):
        raw = _make_synthetic_png(f"MKT-{code.upper()}".encode("ascii"))
        (charts_dir / f"{code}_latest.png").write_bytes(raw)
        expected_market_bytes.append(
            (f"images/t27_{idx}_{code}_latest.png", raw, hashlib.sha256(raw).hexdigest())
        )

    run_id = str(uuid4())
    run_dir = path_map.backend_run_artifacts_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    outside_target = tmp_path / "outside_outbox_target.json"
    # Plant legacy `.tmp.outbox.json.<pid>` symlink to verify scheduler T27 write never follows it
    os.symlink(outside_target, run_dir / f".tmp.outbox.json.{os.getpid()}")

    markdown = _make_synthetic_t27_markdown()
    fake_outcome = ContainerInspectionOutcome(
        container_id="cid-synth-t27",
        exit_code=0,
        oom_killed=False,
        running=False,
        log_tail=markdown,
    )

    finalized_calls: list[dict[str, Any]] = []

    async def _fake_finalize(conn: Any, **kwargs: Any) -> tuple[bool, int | None]:
        finalized_calls.append(kwargs)
        return True, 0

    monkeypatch.setattr(
        sched_mod,
        "start_claimed_container_run",
        create_autospec(sched_mod.start_claimed_container_run, return_value="cid-synth-t27"),
    )
    monkeypatch.setattr(
        sched_mod,
        "monitor_container_until_exit",
        create_autospec(sched_mod.monitor_container_until_exit, return_value=(fake_outcome, False)),
    )
    monkeypatch.setattr(
        sched_mod,
        "finalize_task_run",
        create_autospec(sched_mod.finalize_task_run, side_effect=_fake_finalize),
    )

    slot = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    claimed_run = sched_mod.ClaimedTaskRun(
        run_id=run_id,
        job_key=T27_JOB_KEY,
        generation=1,
        runner="container",
        command_argv=["python3", "t27.py"],
        workdir="/workspace",
        timeout_seconds=60,
        no_output_timeout_seconds=60,
        required_secrets=[],
        notify_enabled=True,
        scheduled_slot_utc=slot,
        deadline_utc=slot,
    )

    await sched_mod.execute_claimed_container_run(
        object(),
        lock_conn=object(),
        docker_client=create_autospec(DataTaskDockerClient, instance=True),
        claimed=claimed_run,
        path_map=path_map,
    )

    assert not outside_target.exists()
    outbox_file = run_dir / "outbox.json"
    assert outbox_file.is_file() and not outbox_file.is_symlink()
    persisted_outbox = finalized_calls[0]["outbox_payload"]
    assert json.loads(outbox_file.read_text(encoding="utf-8")) == persisted_outbox

    plan = build_data_task_delivery_plan(
        run_id=run_id,
        job_key=T27_JOB_KEY,
        raw_outbox=persisted_outbox,
        run_artifacts_dir=run_dir,
    )
    assert len(plan.items) == 1
    card_images = plan.items[0].images
    assert [plan.artifacts_by_id[img.artifact_id].rel_path for img in card_images] == [
        m[0] for m in expected_market_bytes
    ]
    assert [img.size_bytes for img in card_images] == [len(m[1]) for m in expected_market_bytes]
    assert [img.sha256 for img in card_images] == [m[2] for m in expected_market_bytes]


@pytest.mark.asyncio
async def test_bounded_run_metadata_and_database_precedence_across_scheduler_and_api_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§3: Valid DB outbox takes strict precedence with zero disk metadata reads; fallback is bounded & safe."""
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    import shutil
    import subprocess
    import tempfile

    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        DataTaskDockerClient,
        read_run_artifacts,
    )
    from src.dalton.data_jobs.safe_fs import MAX_RUN_METADATA_BYTES

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    outside_secret = tmp_path / "outside_secret_outbox.json"
    outside_secret.write_text('{"feishu_cards": [{"card": {"schema": "2.0"}}]}', encoding="utf-8")

    # -------------------------------------------------------------------------
    # 1. DB outbox precedence despite hostile symlink / oversized disk `outbox.json` & `frozen_manifest.json`
    # -------------------------------------------------------------------------
    db_run_id = str(uuid4())
    db_run_dir = path_map.backend_run_artifacts_dir(db_run_id)
    (db_run_dir / "images").mkdir(parents=True, exist_ok=True)
    chart_bytes = _make_synthetic_png(b"DB-PRECEDENCE")
    (db_run_dir / "images" / "c0.png").write_bytes(chart_bytes)
    # Plant hostile symlink at `outbox.json` AND oversized file at `frozen_manifest.json`
    os.symlink(outside_secret, db_run_dir / "outbox.json")
    (db_run_dir / "frozen_manifest.json").write_bytes(b"{" + b"x" * (MAX_RUN_METADATA_BYTES + 128))

    valid_db_outbox = {
        "feishu_cards": [
            {
                "card": {
                    "schema": "2.0",
                    "body": {"elements": [{"tag": "__img__", "path": "p0"}]},
                },
                "images": [{"placeholder": "p0", "path": "images/c0.png"}],
            }
        ]
    }

    loaded_from_db = dtn_db._load_persisted_run_raw_outbox(
        db_run_id,
        "softbank-nav-monitor",
        db_outbox_payload=valid_db_outbox,
        log_tail=None,
        path_map=path_map,
    )
    assert loaded_from_db == valid_db_outbox

    _, _, resolved_sched_payload = sched_mod._resolve_run_notify_payload(
        db_run_id,
        "softbank-nav-monitor",
        db_outbox_payload=valid_db_outbox,
        log_tail=None,
        path_map=path_map,
    )
    assert resolved_sched_payload["expected_item_count"] == 1
    assert "_metadata_error_code" not in resolved_sched_payload

    # -------------------------------------------------------------------------
    # 2. Absent DB outbox fallback: valid disk `outbox.json` works WITHOUT opening `frozen_manifest.json`;
    #    missing `outbox.json` preserves normal `None` / stdout fallback; hostile files fail with classified codes
    # -------------------------------------------------------------------------
    fallback_run_id = str(uuid4())
    fb_dir = path_map.backend_run_artifacts_dir(fallback_run_id)
    fb_dir.mkdir(parents=True, exist_ok=True)
    (fb_dir / "outbox.json").write_text(
        json.dumps({"items": [{"text": "Fallback item 0"}]}),
        encoding="utf-8",
    )
    # Poison `frozen_manifest.json` as a symlink to outside file -> notification path must NEVER open it!
    os.symlink(outside_secret, fb_dir / "frozen_manifest.json")

    assert dtn_db._load_persisted_run_raw_outbox(
        fallback_run_id,
        T26_JOB_KEY,
        db_outbox_payload=None,
        log_tail=None,
        path_map=path_map,
    ) == {"items": [{"text": "Fallback item 0"}]}

    _, _, fb_sched = sched_mod._resolve_run_notify_payload(
        fallback_run_id,
        T26_JOB_KEY,
        db_outbox_payload=None,
        log_tail=None,
        path_map=path_map,
    )
    assert fb_sched["expected_item_count"] == 1
    assert "_metadata_error_code" not in fb_sched

    # Execution completion DOES read `frozen_manifest.json` with strict=True and rejects the symlink!
    with pytest.raises(Exception) as exc_manifest_sym:
        read_run_artifacts(fallback_run_id, path_map=path_map, strict=True)
    assert getattr(exc_manifest_sym.value, "code", None) == "symlink_rejected"

    # Missing files return normal `(None, None)` and preserve stdout fallback
    missing_run_id = str(uuid4())
    assert read_run_artifacts(missing_run_id, path_map=path_map, strict=True) == (None, None)
    _, _, t32_stdout_payload = sched_mod._resolve_run_notify_payload(
        missing_run_id,
        "quantum-ew-monitor",
        db_outbox_payload=None,
        log_tail="ALERT_FOUND: synthetic quantum signal",
        path_map=path_map,
    )
    assert t32_stdout_payload["expected_item_count"] == 1
    assert "_outbox_missing" not in t32_stdout_payload

    # Symlink `outbox.json` leaf (reproducing `.agy/outbox_symlink_diagnostic.json`) & oversized metadata (> 1 MiB)
    sym_run_id = str(uuid4())
    sym_dir = path_map.backend_run_artifacts_dir(sym_run_id)
    sym_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(outside_secret, sym_dir / "outbox.json")

    with pytest.raises(DataTaskArtifactError) as exc_api_sym:
        dtn_db._load_persisted_run_raw_outbox(
            sym_run_id,
            "softbank-nav-monitor",
            db_outbox_payload=None,
            log_tail=None,
            path_map=path_map,
        )
    assert exc_api_sym.value.code == "symlink_rejected"
    _, _, sym_sched = sched_mod._resolve_run_notify_payload(
        sym_run_id,
        "softbank-nav-monitor",
        db_outbox_payload=None,
        log_tail=None,
        path_map=path_map,
    )
    assert sym_sched.get("_metadata_error_code") == "symlink_rejected"

    oversized_run_id = str(uuid4())
    ov_dir = path_map.backend_run_artifacts_dir(oversized_run_id)
    ov_dir.mkdir(parents=True, exist_ok=True)
    (ov_dir / "outbox.json").write_bytes(
        b'{"pad":"' + (b"a" * MAX_RUN_METADATA_BYTES) + b'"}'
    )
    with pytest.raises(DataTaskArtifactError) as exc_ov:
        dtn_db._load_persisted_run_raw_outbox(
            oversized_run_id,
            "softbank-nav-monitor",
            db_outbox_payload=None,
            log_tail=None,
            path_map=path_map,
        )
    assert exc_ov.value.code == "metadata_too_large"
    _, _, ov_sched = sched_mod._resolve_run_notify_payload(
        oversized_run_id,
        "softbank-nav-monitor",
        db_outbox_payload=None,
        log_tail=None,
        path_map=path_map,
    )
    assert ov_sched.get("_metadata_error_code") == "metadata_too_large"

    # Verify `execute_claimed_container_run` fails the run cleanly on hostile disk metadata
    recorded_finalizations: list[dict[str, Any]] = []

    async def _capture_finalize(conn: Any, **kwargs: Any) -> tuple[bool, int | None]:
        recorded_finalizations.append(kwargs)
        return True, 0

    monkeypatch.setattr(
        sched_mod,
        "start_claimed_container_run",
        create_autospec(sched_mod.start_claimed_container_run, return_value="cid-synth-hostile"),
    )
    monkeypatch.setattr(
        sched_mod,
        "monitor_container_until_exit",
        create_autospec(
            sched_mod.monitor_container_until_exit,
            return_value=(
                ContainerInspectionOutcome(
                    container_id="cid-synth-hostile",
                    exit_code=0,
                    oom_killed=False,
                    running=False,
                    log_tail="",
                ),
                False,
            ),
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "finalize_task_run",
        create_autospec(sched_mod.finalize_task_run, side_effect=_capture_finalize),
    )
    slot = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
    await sched_mod.execute_claimed_container_run(
        object(),
        lock_conn=object(),
        docker_client=create_autospec(DataTaskDockerClient, instance=True),
        claimed=sched_mod.ClaimedTaskRun(
            run_id=sym_run_id,
            job_key="softbank-nav-monitor",
            generation=1,
            runner="container",
            command_argv=["python3", "sb.py"],
            workdir="/workspace",
            timeout_seconds=60,
            no_output_timeout_seconds=60,
            required_secrets=[],
            notify_enabled=True,
            scheduled_slot_utc=slot,
            deadline_utc=slot,
        ),
        path_map=path_map,
    )
    eval_res = recorded_finalizations[0]["evaluation"]
    assert eval_res.status == "failed"
    assert eval_res.failure_reason == "invalid_run_metadata:symlink_rejected"

    # Verify FastAPI `/plan` endpoint converts hostile metadata when DB outbox is NULL into clean `authorized: False` (not 500!)
    @asynccontextmanager
    async def _fake_conn(_c: Any = None):
        class _Cur:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

            async def execute(self, sql: str, _params: Any = None) -> None:
                self._sql = sql

            async def fetchall(self) -> list[dict[str, Any]]:
                assert "FROM dalton_notify_deliveries" in self._sql
                return []

            async def fetchone(self) -> dict[str, Any] | None:
                if "FROM dalton_data_task_runs" in self._sql:
                    return {
                        "run_id": sym_run_id,
                        "job_key": "softbank-nav-monitor",
                        "status": "succeeded",
                        "notify_status": "pending_dispatch",
                        "outbox_payload": None,
                        "log_tail": None,
                        "def_job_key": "softbank-nav-monitor",
                        "task_enabled": True,
                        "task_notify_enabled": True,
                    }
                if "FROM dalton_channel_identities" in self._sql:
                    return {"platform_user_id": "ou_synth_pm"}
                return None

        class _Conn:
            @asynccontextmanager
            async def transaction(self):
                yield

            def cursor(self, **_kw):
                return _Cur()

        yield _Conn()

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("DALTON_PM_USER_IDS", "pm_meta_owner")
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={"pm_meta_owner": "admin"},
        holder_user_id="pm_meta_owner",
        patch_members_db=False,
    )
    monkeypatch.setattr(
        dtn_db,
        "get_db_connection",
        create_autospec(dtn_db.get_db_connection, side_effect=_fake_conn),
    )
    monkeypatch.setattr(
        dtn_db,
        "build_path_map",
        create_autospec(dtn_db.build_path_map, return_value=path_map),
    )
    monkeypatch.setattr(
        dtn_db,
        "evaluate_user_notify_eligibility",
        create_autospec(
            dtn_db.evaluate_user_notify_eligibility,
            return_value=(True, None, ["feishu:@me"]),
        ),
    )
    app = FastAPI()
    app.include_router(dalton_router)
    with TestClient(app) as tc:
        r_plan = tc.post(
            "/api/v1/dalton/channels/internal/data-task-notifications/plan",
            headers={"X-Service-Token": SERVICE_TOKEN},
            json={"run_id": sym_run_id, "target": "feishu:@me"},
        )
        assert r_plan.status_code == 200
        assert r_plan.json()["authorized"] is False
        assert r_plan.json()["code"] == "symlink_rejected"

    # -------------------------------------------------------------------------
    # 3. Isolated bounded subprocess check for writerless FIFO `outbox.json` & `frozen_manifest.json`
    # -------------------------------------------------------------------------
    fifo_tmp = Path(tempfile.mkdtemp(prefix="dalton-meta-fifo-"))
    proc: subprocess.Popen[str] | None = None
    try:
        project_root = Path(__file__).resolve().parents[3]
        child_code = "\n".join(
            [
                "import json, os, signal, uuid",
                "from pathlib import Path",
                "from src.dalton.data_jobs.container_runner import build_path_map, read_run_artifacts",
                "from src.dalton.data_jobs.notification_payloads import DataTaskArtifactError",
                "from src.dalton.data_jobs import scheduler as sched_mod",
                "from src.dalton.database import data_task_notifications as dtn_db",
                "signal.alarm(3)",
                f"base = Path({str(fifo_tmp)!r})",
                "pm = build_path_map(host_var_dir=base / 'h', backend_var_dir=base / 'b')",
                # Run A: valid `outbox.json`, writerless FIFO at `frozen_manifest.json` -> notification must NOT open manifest; strict completion rejects FIFO promptly
                "rid_a = str(uuid.uuid4())",
                "dir_a = pm.backend_run_artifacts_dir(rid_a)",
                "dir_a.mkdir(parents=True, exist_ok=True)",
                "(dir_a / 'outbox.json').write_text(json.dumps({'items': [{'text': 'ok'}]}), encoding='utf-8')",
                "os.mkfifo(dir_a / 'frozen_manifest.json')",
                "a_api = dtn_db._load_persisted_run_raw_outbox(rid_a, 'us-topbottom-dm-v23', db_outbox_payload=None, log_tail=None, path_map=pm)",
                "_, _, a_sched = sched_mod._resolve_run_notify_payload(rid_a, 'us-topbottom-dm-v23', db_outbox_payload=None, log_tail=None, path_map=pm)",
                "manifest_fifo_code = None",
                "try:",
                "    read_run_artifacts(rid_a, path_map=pm, strict=True)",
                "except Exception as exc:",
                "    manifest_fifo_code = getattr(exc, 'code', None)",
                # Run B: writerless FIFO at `outbox.json` -> DB precedence ignores it; absent-DB rejects promptly without blocking
                "rid_b = str(uuid.uuid4())",
                "dir_b = pm.backend_run_artifacts_dir(rid_b)",
                "dir_b.mkdir(parents=True, exist_ok=True)",
                "os.mkfifo(dir_b / 'outbox.json')",
                "b_db_prec = dtn_db._load_persisted_run_raw_outbox(rid_b, 'us-topbottom-dm-v23', db_outbox_payload={'items': [{'text': 'from-db'}]}, log_tail=None, path_map=pm)",
                "outbox_fifo_api = None",
                "try:",
                "    dtn_db._load_persisted_run_raw_outbox(rid_b, 'us-topbottom-dm-v23', db_outbox_payload=None, log_tail=None, path_map=pm)",
                "except DataTaskArtifactError as exc:",
                "    outbox_fifo_api = exc.code",
                "_, _, outbox_fifo_sched = sched_mod._resolve_run_notify_payload(rid_b, 'us-topbottom-dm-v23', db_outbox_payload=None, log_tail=None, path_map=pm)",
                "signal.alarm(0)",
                "print(json.dumps({",
                "    'a_api_ok': a_api == {'items': [{'text': 'ok'}]},",
                "    'a_sched_count': a_sched.get('expected_item_count'),",
                "    'manifest_fifo_code': manifest_fifo_code,",
                "    'b_db_prec_ok': b_db_prec == {'items': [{'text': 'from-db'}]},",
                "    'outbox_fifo_api': outbox_fifo_api,",
                "    'outbox_fifo_sched_err': outbox_fifo_sched.get('_metadata_error_code'),",
                "}), flush=True)",
            ]
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code],
            cwd=project_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            stdout_text, stderr_text = proc.communicate(timeout=15.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5.0)
            pytest.fail(
                "Metadata FIFO child did not finish within the 15s process timeout"
            )
        assert proc.returncode == 0, f"Child subprocess failed: {stderr_text}"
        parsed_res = json.loads(stdout_text.strip().splitlines()[-1])
        assert parsed_res == {
            "a_api_ok": True,
            "a_sched_count": 1,
            "manifest_fifo_code": "non_regular_file",
            "b_db_prec_ok": True,
            "outbox_fifo_api": "non_regular_file",
            "outbox_fifo_sched_err": "non_regular_file",
        }
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
        shutil.rmtree(fifo_tmp, ignore_errors=True)


@pytest.mark.asyncio
async def test_reconcile_uncertain_data_task_deliveries_expected_count_and_db_read_failure_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§4 (unit): Frozen payload item-count derivation is strict and DB read errors leave uncertain state intact."""
    from contextlib import asynccontextmanager

    assert dtn_db._derive_expected_item_count_from_persisted_payload(
        {"expected_item_count": 2, "text": "summary"}
    ) == 2
    assert dtn_db._derive_expected_item_count_from_persisted_payload(
        {
            "feishu_cards": [
                {"card": {"schema": "2.0"}},
                {"card": {"schema": "2.0"}},
            ]
        }
    ) == 2
    assert dtn_db._derive_expected_item_count_from_persisted_payload(
        {"items": [{"index": 0, "text": "a"}, {"index": 1, "text": "b"}]}
    ) == 2
    # Non-contiguous item indices or empty payload -> refused (`None`)
    assert dtn_db._derive_expected_item_count_from_persisted_payload(
        {"items": [{"index": 0, "text": "a"}, {"index": 2, "text": "b"}]}
    ) is None
    assert dtn_db._derive_expected_item_count_from_persisted_payload({}) is None

    # Database read error inside `reconcile_uncertain_data_task_deliveries` leaves state intact and returns 0
    executed_statements: list[str] = []

    @asynccontextmanager
    async def _broken_read_conn(_c: Any = None):
        class _Cur:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

            async def execute(self, sql: str, _params: Any = None) -> None:
                executed_statements.append(sql)
                raise RuntimeError("simulated transient PostgreSQL read error")

        class _Conn:
            def cursor(self, **_kw):
                return _Cur()

        yield _Conn()

    monkeypatch.setattr(
        dtn_db,
        "get_db_connection",
        create_autospec(dtn_db.get_db_connection, side_effect=_broken_read_conn),
    )

    reconciled_count = await dtn_db.reconcile_uncertain_data_task_deliveries(limit=5)
    assert reconciled_count == 0
    assert len(executed_statements) == 1
    assert "UPDATE " not in executed_statements[0]


def test_safe_atomic_write_bytes_rejects_temp_replacement_symlink_and_regular_file_preserving_destination(
    tmp_path: Path,
) -> None:
    """Temp-file identity verification rejects symlink or regular-file replacement before publish without unlinking replacement."""
    from src.dalton.data_jobs.safe_fs import SafeFsError, safe_atomic_write_bytes

    anchor = tmp_path / "anchor"
    anchor.mkdir(parents=True, exist_ok=True)
    rel_parts = ("runs", "r-temp-verify", "outbox.json")
    dest = anchor.joinpath(*rel_parts)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"valid previous")

    outside_file = tmp_path / "outside_target.txt"
    outside_file.write_bytes(b"outside untouched")

    # 1. Replace temp file with an outside symlink before publish
    replaced_tmp_symlink: list[Path] = []

    def _replace_with_symlink(tmp_name: str) -> None:
        tmp_entry = dest.parent / tmp_name
        tmp_entry.unlink()
        os.symlink(outside_file, tmp_entry)
        replaced_tmp_symlink.append(tmp_entry)

    with pytest.raises(SafeFsError) as exc_sym:
        safe_atomic_write_bytes(
            anchor,
            rel_parts,
            b"new payload 1",
            anchor_dir=anchor,
            _on_before_publish=_replace_with_symlink,
        )
    assert exc_sym.value.code == "symlink_rejected"
    assert len(replaced_tmp_symlink) == 1
    assert dest.is_symlink() is False
    assert dest.read_bytes() == b"valid previous"
    assert outside_file.read_bytes() == b"outside untouched"
    # Cleanup must NOT unlink the replacement symlink whose inode differs from tmp_fd
    assert replaced_tmp_symlink[0].is_symlink() is True
    replaced_tmp_symlink[0].unlink()

    # 2. Replace temp file with a different regular file (different inode) before publish
    replaced_tmp_regular: list[Path] = []

    def _replace_with_other_regular_file(tmp_name: str) -> None:
        tmp_entry = dest.parent / tmp_name
        tmp_entry.unlink()
        tmp_entry.write_bytes(b"attacker swapped regular file")
        replaced_tmp_regular.append(tmp_entry)

    with pytest.raises(SafeFsError) as exc_reg:
        safe_atomic_write_bytes(
            anchor,
            rel_parts,
            b"new payload 2",
            anchor_dir=anchor,
            _on_before_publish=_replace_with_other_regular_file,
        )
    assert exc_reg.value.code == "symlink_rejected"
    assert len(replaced_tmp_regular) == 1
    assert dest.is_symlink() is False
    assert dest.read_bytes() == b"valid previous"
    # Cleanup must NOT unlink another writer's regular file whose inode differs from tmp_fd
    assert replaced_tmp_regular[0].is_file() is True
    assert replaced_tmp_regular[0].read_bytes() == b"attacker swapped regular file"
    replaced_tmp_regular[0].unlink()

    # 3. Normal write still succeeds and atomically updates destination
    safe_atomic_write_bytes(anchor, rel_parts, b"valid updated", anchor_dir=anchor)
    assert dest.is_symlink() is False
    assert dest.read_bytes() == b"valid updated"


@pytest.mark.asyncio
async def test_persisted_image_metadata_preparation_t52_t54_and_delivery_verification_rejects_modified_or_unprepared_images(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Image size_bytes + sha256 are persisted at run finalization and strictly verified on plan and artifact download."""
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone

    from src.dalton.data_jobs import scheduler as sched
    from src.dalton.data_jobs.container_runner import ContainerInspectionOutcome
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.notification_payloads import (
        DataTaskNotificationError,
        DataTaskNotificationPrepError,
        build_data_task_delivery_plan,
        prepare_run_outbox_image_metadata,
        read_validated_run_artifact,
    )

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    png_v1 = _make_valid_png_bytes(width=18, height=18, rgb=(20, 90, 180))
    png_same_len_diff_sha = _make_valid_png_bytes(width=18, height=18, rgb=(200, 40, 60))
    png_v2_diff_len = _make_valid_png_bytes(width=32, height=24, rgb=(40, 160, 80))
    assert len(png_v1) == len(png_same_len_diff_sha)
    assert len(png_v1) != len(png_v2_diff_len)
    assert hashlib.sha256(png_same_len_diff_sha).hexdigest() != hashlib.sha256(png_v1).hexdigest()

    # --- 1. Representative T52 and T54 finalization via `finalize_task_run` persists `size_bytes` and `sha256` ---
    executed_updates: list[dict[str, Any]] = []

    class _FakeCur:
        rowcount = 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            _ = sql
            if isinstance(params, dict) and "terminal_status" in params:
                executed_updates.append(dict(params))

        async def fetchone(self):
            return {"consecutive_failures": 0}

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self):
            yield

        def cursor(self, **_kw):
            return _FakeCur()

    monkeypatch.setattr(
        sched,
        "check_scheduler_lock",
        create_autospec(sched.check_scheduler_lock, return_value=None),
    )
    monkeypatch.setattr(
        sched,
        "freeze_task_run_artifacts",
        create_autospec(sched.freeze_task_run_artifacts, return_value=None),
    )
    monkeypatch.setattr(
        sched,
        "cleanup_run_secrets_dir",
        create_autospec(sched.cleanup_run_secrets_dir, return_value=None),
    )

    slot_utc = datetime(2026, 4, 15, 12, 0, tzinfo=timezone.utc)
    for idx, (job_key, title) in enumerate(
        [
            ("softbank-nav-monitor", "T52 SoftBank NAV 监控"),
            ("tsmc-adr-premium", "T54 TSMC ADR 溢价监控"),
        ]
    ):
        run_id = f"00000000-0000-4000-8000-00000000050{idx}"
        run_dir = path_map.backend_run_artifacts_dir(run_id)
        (run_dir / "images").mkdir(parents=True, exist_ok=True)
        img_file = run_dir / "images" / "card_0_img_0.png"
        img_file.write_bytes(png_v1)

        card_schema = {
            "schema": "2.0",
            "header": {"title": {"tag": "plain_text", "content": title}},
            "body": {
                "elements": [
                    {"tag": "markdown", "content": f"Section for {job_key}"},
                    {"tag": "__img__", "path": "__FEISHU_IMG_0_0__"},
                ]
            },
        }
        raw_outbox = {
            "text": f"{title} summary",
            "feishu_cards": [
                {
                    "card": copy.deepcopy(card_schema),
                    "images": [
                        {
                            "placeholder": "__FEISHU_IMG_0_0__",
                            "path": "images/card_0_img_0.png",
                        }
                    ],
                }
            ],
        }
        (run_dir / "outbox.json").write_text(
            json.dumps(raw_outbox, ensure_ascii=False),
            encoding="utf-8",
        )

        claimed = sched.ClaimedTaskRun(
            run_id=run_id,
            job_key=job_key,
            generation=1,
            runner="container",
            command_argv=["python", "-m", "task"],
            workdir="/workspace",
            timeout_seconds=120,
            no_output_timeout_seconds=60,
            required_secrets=[],
            notify_enabled=True,
            scheduled_slot_utc=slot_utc,
            deadline_utc=slot_utc,
            trigger_source="cron",
            is_trial=False,
        )
        committed, _ = await sched.finalize_task_run(
            _FakeConn(),
            lock_conn=object(),
            docker_client=None,
            claimed=claimed,
            container_id=None,
            outcome=ContainerInspectionOutcome(
                container_id="cid-prep",
                running=False,
                exit_code=0,
                oom_killed=False,
                log_tail="ok",
            ),
            evaluation=TaskEvaluationResult(ok=True, status="succeeded"),
            outbox_payload=raw_outbox,
            frozen_manifest={"job_key": job_key, "status": "ok"},
            path_map=path_map,
        )
        assert committed is True
        last_update = executed_updates[-1]
        assert last_update["terminal_status"] == "succeeded"
        assert last_update["notify_status"] == "pending_dispatch"
        persisted_outbox = json.loads(last_update["outbox_payload"])
        assert persisted_outbox["feishu_cards"][0]["card"] == card_schema
        img_meta = persisted_outbox["feishu_cards"][0]["images"][0]
        assert img_meta["size_bytes"] == len(png_v1)
        assert img_meta["sha256"] == hashlib.sha256(png_v1).hexdigest()

        # Plan and artifact download succeed with intact image bytes
        plan = build_data_task_delivery_plan(
            run_id=run_id,
            job_key=job_key,
            raw_outbox=persisted_outbox,
            run_artifacts_dir=run_dir,
        )
        assert len(plan.items) == 1
        expected_plan_card = copy.deepcopy(card_schema)
        expected_plan_card["body"]["elements"][1]["path"] = "artifact:card0-img0"
        assert plan.items[0].card == expected_plan_card
        assert len(plan.items[0].images) == 1
        art_desc = plan.items[0].images[0]
        assert art_desc.artifact_id == "card0-img0"
        assert art_desc.size_bytes == len(png_v1)
        assert art_desc.sha256 == hashlib.sha256(png_v1).hexdigest()

        art = read_validated_run_artifact(
            run_id=run_id,
            artifact_id=art_desc.artifact_id,
            plan=plan,
            run_artifacts_dir=run_dir,
        )
        assert art.content == png_v1
        assert art.size_bytes == len(png_v1)
        assert art.sha256 == hashlib.sha256(png_v1).hexdigest()

        # --- 2. Same-byte-length valid replacement PNG is rejected by both plan rebuild and artifact download ---
        img_file.write_bytes(png_same_len_diff_sha)
        with pytest.raises(DataTaskNotificationError) as exc_same_len_plan:
            build_data_task_delivery_plan(
                run_id=run_id,
                job_key=job_key,
                raw_outbox=persisted_outbox,
                run_artifacts_dir=run_dir,
            )
        assert exc_same_len_plan.value.code == "artifact_sha256_mismatch"

        with pytest.raises(DataTaskNotificationError) as exc_same_len_dl:
            read_validated_run_artifact(
                run_id=run_id,
                artifact_id=art_desc.artifact_id,
                plan=plan,
                run_artifacts_dir=run_dir,
            )
        assert exc_same_len_dl.value.code == "artifact_sha256_mismatch"

        # Different-byte-length valid replacement PNG is rejected with `artifact_size_mismatch`
        img_file.write_bytes(png_v2_diff_len)
        with pytest.raises(DataTaskNotificationError) as exc_diff_len_plan:
            build_data_task_delivery_plan(
                run_id=run_id,
                job_key=job_key,
                raw_outbox=persisted_outbox,
                run_artifacts_dir=run_dir,
            )
        assert exc_diff_len_plan.value.code == "artifact_size_mismatch"

        with pytest.raises(DataTaskNotificationError) as exc_diff_len_dl:
            read_validated_run_artifact(
                run_id=run_id,
                artifact_id=art_desc.artifact_id,
                plan=plan,
                run_artifacts_dir=run_dir,
            )
        assert exc_diff_len_dl.value.code == "artifact_size_mismatch"

        # Corrupt non-PNG bytes of identical length are rejected by MIME/header validation (`unsupported_media_type`)
        img_file.write_bytes(b"NOT-A-VALID-PNG!" + b"x" * (len(png_v1) - 16))
        with pytest.raises(DataTaskNotificationError) as exc_corrupt:
            build_data_task_delivery_plan(
                run_id=run_id,
                job_key=job_key,
                raw_outbox=persisted_outbox,
                run_artifacts_dir=run_dir,
            )
        assert exc_corrupt.value.code == "unsupported_media_type"

        # Restore original PNG for subsequent checks
        img_file.write_bytes(png_v1)

    # --- 3. Missing or malformed persisted metadata is rejected on plan/download without recomputing from disk ---
    t52_dir = path_map.backend_run_artifacts_dir("00000000-0000-4000-8000-000000000500")
    for bad_img_entry, expected_err_code in [
        ({"placeholder": "__FEISHU_IMG_0_0__", "path": "images/card_0_img_0.png"}, "artifact_metadata_missing"),
        (
            {
                "placeholder": "__FEISHU_IMG_0_0__",
                "path": "images/card_0_img_0.png",
                "size_bytes": 0,
                "sha256": hashlib.sha256(png_v1).hexdigest(),
            },
            "artifact_size_invalid",
        ),
        (
            {
                "placeholder": "__FEISHU_IMG_0_0__",
                "path": "images/card_0_img_0.png",
                "size_bytes": True,
                "sha256": hashlib.sha256(png_v1).hexdigest(),
            },
            "artifact_size_invalid",
        ),
        (
            {
                "placeholder": "__FEISHU_IMG_0_0__",
                "path": "images/card_0_img_0.png",
                "size_bytes": len(png_v1),
                "sha256": "not-a-valid-sha256",
            },
            "artifact_sha256_invalid",
        ),
    ]:
        unprepared_outbox = {
            "text": "unprepared",
            "feishu_cards": [
                {
                    "card": {
                        "schema": "2.0",
                        "body": {"elements": [{"tag": "__img__", "path": "__FEISHU_IMG_0_0__"}]},
                    },
                    "images": [bad_img_entry],
                }
            ],
        }
        with pytest.raises(DataTaskNotificationError) as exc_bad_meta:
            build_data_task_delivery_plan(
                run_id="00000000-0000-4000-8000-000000000500",
                job_key="softbank-nav-monitor",
                raw_outbox=unprepared_outbox,
                run_artifacts_dir=t52_dir,
            )
        assert exc_bad_meta.value.code == expected_err_code

    # --- 4. Already-supplied mismatched or malformed metadata is rejected during preparation and fails the run ---
    for supplied_bad_entry, expected_prep_code in [
        (
            {
                "placeholder": "__FEISHU_IMG_0_0__",
                "path": "images/card_0_img_0.png",
                "size_bytes": len(png_v1) + 5,
                "sha256": hashlib.sha256(png_v1).hexdigest(),
            },
            "artifact_size_mismatch",
        ),
        (
            {
                "placeholder": "__FEISHU_IMG_0_0__",
                "path": "images/card_0_img_0.png",
                "size_bytes": len(png_v1),
                "sha256": "0" * 64,
            },
            "artifact_sha256_mismatch",
        ),
        (
            {
                "placeholder": "__FEISHU_IMG_0_0__",
                "path": "images/card_0_img_0.png",
                "size_bytes": -10,
            },
            "artifact_size_invalid",
        ),
        (
            {
                "placeholder": "__FEISHU_IMG_0_0__",
                "path": "images/card_0_img_0.png",
                "sha256": "bad-digest",
            },
            "artifact_sha256_invalid",
        ),
    ]:
        bad_supplied_outbox = {
            "text": "supplied mismatch",
            "feishu_cards": [
                {
                    "card": {
                        "schema": "2.0",
                        "body": {"elements": [{"tag": "__img__", "path": "__FEISHU_IMG_0_0__"}]},
                    },
                    "images": [supplied_bad_entry],
                }
            ],
        }
        with pytest.raises(DataTaskNotificationPrepError) as exc_prep:
            prepare_run_outbox_image_metadata(
                bad_supplied_outbox,
                run_artifacts_dir=t52_dir,
                job_key="softbank-nav-monitor",
            )
        assert exc_prep.value.code == expected_prep_code

    # Verify `finalize_task_run` marks run `failed` with `outbox_payload=None` and `notify_status='skipped'` on prep error
    bad_run_id = "00000000-0000-4000-8000-000000000599"
    bad_run_dir = path_map.backend_run_artifacts_dir(bad_run_id)
    (bad_run_dir / "images").mkdir(parents=True, exist_ok=True)
    (bad_run_dir / "images" / "card_0_img_0.png").write_bytes(png_v1)
    mismatched_outbox = {
        "text": "mismatched digest",
        "feishu_cards": [
            {
                "card": {
                    "schema": "2.0",
                    "body": {"elements": [{"tag": "__img__", "path": "__FEISHU_IMG_0_0__"}]},
                },
                "images": [
                    {
                        "placeholder": "__FEISHU_IMG_0_0__",
                        "path": "images/card_0_img_0.png",
                        "size_bytes": len(png_v1),
                        "sha256": "f" * 64,
                    }
                ],
            }
        ],
    }
    claimed_bad = sched.ClaimedTaskRun(
        run_id=bad_run_id,
        job_key="softbank-nav-monitor",
        generation=1,
        runner="container",
        command_argv=["python", "-m", "task"],
        workdir="/workspace",
        timeout_seconds=120,
        no_output_timeout_seconds=60,
        required_secrets=[],
        notify_enabled=True,
        scheduled_slot_utc=slot_utc,
        deadline_utc=slot_utc,
        trigger_source="cron",
        is_trial=False,
    )
    committed_bad, _ = await sched.finalize_task_run(
        _FakeConn(),
        lock_conn=object(),
        docker_client=None,
        claimed=claimed_bad,
        container_id=None,
        outcome=ContainerInspectionOutcome(
            container_id="cid-bad",
            running=False,
            exit_code=0,
            oom_killed=False,
            log_tail="ok",
        ),
        evaluation=TaskEvaluationResult(ok=True, status="succeeded"),
        outbox_payload=mismatched_outbox,
        frozen_manifest={"job_key": "softbank-nav-monitor", "status": "ok"},
        path_map=path_map,
    )
    assert committed_bad is True
    failed_update = executed_updates[-1]
    assert failed_update["terminal_status"] == "failed"
    assert failed_update["notify_status"] == "skipped"
    assert failed_update["outbox_payload"] is None
    assert "report_preparation_failed" in str(failed_update["failure_reason"])

    # --- 5. Text-only records without images continue to build plans without image metadata ---
    text_only_plan = build_data_task_delivery_plan(
        run_id="00000000-0000-4000-8000-000000000500",
        job_key="softbank-nav-monitor",
        raw_outbox={"text": "text-only summary", "items": [{"index": 0, "text": "item 0"}]},
        run_artifacts_dir=t52_dir,
    )
    assert len(text_only_plan.items) == 1
    assert len(text_only_plan.artifacts_by_id) == 0


@pytest.mark.asyncio
async def test_outer_reconcile_identity_inspection_and_enforcement_rejects_conflicts_and_partial_metadata() -> None:
    """Persisted outer notification identity inspection rejects recipient/key conflicts, partial metadata, and disagreeing alias rows."""
    import psycopg

    run_id = "00000000-0000-4000-8000-000000000601"
    keys_a = [
        dtn_db.build_data_task_item_delivery_key(
            run_id=run_id,
            platform="feishu",
            recipient_id="ou_recipient_a",
            item_index=0,
        ),
        dtn_db.build_data_task_item_delivery_key(
            run_id=run_id,
            platform="feishu",
            recipient_id="ou_recipient_a",
            item_index=1,
        ),
    ]
    expected_a = dtn_db.build_reconcile_identity_metadata(
        platform="feishu",
        recipient_id="ou_recipient_a",
        canonical_target_address="feishu:@me",
        delivery_keys=keys_a,
    )

    # 1. Unstamped payload without any reconcile_* keys
    assert dtn_db._inspect_stored_reconcile_identity({"route_key": "data:sb"}, expected_meta=expected_a) == "unstamped"

    # 2. Exact match on all 5 fields
    assert (
        dtn_db._inspect_stored_reconcile_identity(
            {"route_key": "data:sb", **expected_a},
            expected_meta=expected_a,
        )
        == "matches"
    )

    # 3. Partial or malformed stored metadata -> "malformed"
    for malformed_payload in (
        {"reconcile_recipient_id": "ou_recipient_a"},
        {**expected_a, "expected_item_count": True},
        {**expected_a, "expected_item_count": 1},
        {**expected_a, "reconcile_delivery_keys": ["only_one"]},
        {**expected_a, "reconcile_delivery_keys": ["", keys_a[1]]},
    ):
        assert (
            dtn_db._inspect_stored_reconcile_identity(
                malformed_payload,
                expected_meta=expected_a,
            )
            == "malformed"
        )

    # 4. Recipient, canonical target, or ordered key mismatch -> "mismatch"
    keys_b = [
        dtn_db.build_data_task_item_delivery_key(
            run_id=run_id,
            platform="feishu",
            recipient_id="ou_recipient_b",
            item_index=0,
        ),
        dtn_db.build_data_task_item_delivery_key(
            run_id=run_id,
            platform="feishu",
            recipient_id="ou_recipient_b",
            item_index=1,
        ),
    ]
    expected_b = dtn_db.build_reconcile_identity_metadata(
        platform="feishu",
        recipient_id="ou_recipient_b",
        canonical_target_address="feishu:@me",
        delivery_keys=keys_b,
    )
    assert dtn_db._inspect_stored_reconcile_identity(expected_a, expected_meta=expected_b) == "mismatch"
    assert (
        dtn_db._inspect_stored_reconcile_identity(
            {**expected_a, "reconcile_delivery_keys": list(reversed(keys_a))},
            expected_meta=expected_a,
        )
        == "mismatch"
    )

    # 5. Candidate outer rows where one is unstamped and an alias row has conflicting recipient B:
    #    `_persist_reconcile_identity_on_outer_delivery` must reject BEFORE executing any UPDATE.
    executed_queries: list[str] = []

    async def _disagreeing_sql(sql: str, params: Any = None) -> None:
        _ = params
        norm = " ".join(sql.split())
        executed_queries.append(norm)
        if "FROM dalton_notify_deliveries" in norm:
            cur.fetchall.return_value = [
                {
                    "delivery_id": str(uuid4()),
                    "user_id": "pm_owner",
                    "channel": "feishu",
                    "target": "feishu:@me",
                    "status": "pending",
                    "payload_json": {"route_key": "data:sb"},
                },
                {
                    "delivery_id": str(uuid4()),
                    "user_id": "pm_owner",
                    "channel": "feishu",
                    "target": "feishu:user:ou_recipient_a",
                    "status": "pending",
                    "payload_json": {"route_key": "data:sb", **expected_b},
                },
            ]
        elif "FROM dalton_channel_deliveries" in norm:
            cur.fetchall.return_value = []

    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.execute.side_effect = _disagreeing_sql
    outcome = await dtn_db._persist_reconcile_identity_on_outer_delivery(
        cur,
        run_id=run_id,
        job_key="softbank-nav-monitor",
        owner_user_id="pm_owner",
        platform="feishu",
        target_kind="dm",
        requested_target="feishu:user:ou_recipient_a",
        canonical_target_address="feishu:@me",
        recipient_id="ou_recipient_a",
        delivery_keys=keys_a,
    )
    assert outcome.ok is False
    assert outcome.code == "recipient_identity_conflict"
    assert not any(q.startswith("UPDATE dalton_notify_deliveries") for q in executed_queries)


@pytest.mark.asyncio
async def test_native_send_cancellation_and_stale_scanner_version_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-flight native gateway cancellation persists `pending/delivery_uncertain`; pre-send/Bridge cancellation persists `failed/CancelledError`; stale scanner skip enforces row version and uncertain exclusion."""
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    import psycopg

    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.llm.model_prefs import (
        resolve_dalton_notify_enabled,
        resolve_dalton_notify_overrides,
        resolve_dalton_notify_routes,
        resolve_dalton_notify_targets,
    )

    # -------------------------------------------------------------------------
    # 1. `retry_failed_notify_deliveries`: cancellation AFTER `data_task_notify_fn` starts
    #    persists `status='pending', error_code='delivery_uncertain'` (never `failed/CancelledError`)
    # -------------------------------------------------------------------------
    run_retry_cancel = str(uuid4())
    target_group = "feishu:chat:oc_cancel_group"
    observed_ts = datetime(2026, 4, 15, 10, 0, tzinfo=timezone.utc)
    candidate_rows: list[dict[str, Any]] = [
        {
            "execution_id": run_retry_cancel,
            "automation_id": "data:softbank-nav-monitor",
            "user_id": "pm-cancel-1",
            "channel": "feishu",
            "target": target_group,
            "status": "failed",
            "attempt_count": 2,
            "error_code": "ReadTimeout",
            "updated_at": observed_ts,
            "payload_json": {
                "route_key": "data:softbank-nav-monitor",
                "text": "SoftBank NAV",
            },
            "automation_name": None,
            "automation_metadata": None,
            "data_task_enabled": True,
            "data_task_notify_enabled": True,
        }
    ]
    executed_sql: list[tuple[str, Any]] = []

    class _FakeRetryCursor:
        rowcount = 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            executed_sql.append((" ".join(sql.split()), params))

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(candidate_rows)

        async def fetchone(self) -> dict[str, Any] | None:
            return {"attempt_count": 3, "payload_json": candidate_rows[0]["payload_json"]}

    class _FakeRetryConn:
        def cursor(self, **_kw):
            return _FakeRetryCursor()

    @asynccontextmanager
    async def _fake_retry_db_conn(_c: Any = None):
        yield _FakeRetryConn()

    monkeypatch.setattr(
        notify_dispatch_mod,
        "get_db_connection",
        create_autospec(notify_dispatch_mod.get_db_connection, side_effect=_fake_retry_db_conn),
    )
    monkeypatch.setattr(
        dtn_db,
        "reconcile_uncertain_data_task_deliveries",
        create_autospec(dtn_db.reconcile_uncertain_data_task_deliveries, return_value=0),
    )
    monkeypatch.setattr(
        dtn_db,
        "reconcile_single_data_task_delivery_row",
        create_autospec(dtn_db.reconcile_single_data_task_delivery_row, return_value=False),
    )

    recorded_marks: list[dict[str, Any]] = []

    async def _record_mark(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> bool:
        recorded_marks.append(
            {
                "execution_id": execution_id,
                "channel": channel,
                "target": target,
                "status": status,
                "error_code": error_code,
                "reason": reason,
                "expected_status": expected_status,
                "expected_attempt_count": expected_attempt_count,
                "expected_updated_at": expected_updated_at,
                "exclude_uncertain_data_task": exclude_uncertain_data_task,
            }
        )
        return True

    mark_spy = create_autospec(
        notify_dispatch_mod.mark_target_delivery,
        side_effect=_record_mark,
    )

    native_started = asyncio.Event()
    never_finish: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

    async def _blocking_native_notify(
        targets: Any,
        text: str = "",
        card: dict[str, Any] | None = None,
        *,
        images: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
        gateway_url: str | None = None,
        service_token: str | None = None,
        timeout_s: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        _ = (targets, text, card, images, run_id, gateway_url, service_token, timeout_s, http_client)
        native_started.set()
        return await never_finish

    async def _is_admin(_uid: str | None) -> bool:
        return True

    retry_task = asyncio.create_task(
        notify_dispatch_mod.retry_failed_notify_deliveries(
            data_task_notify_fn=create_autospec(
                ct_mod.post_data_task_gateway_notify,
                side_effect=_blocking_native_notify,
            ),
            mark_delivery_fn=mark_spy,
            resolve_enabled_fn=create_autospec(resolve_dalton_notify_enabled, return_value=True),
            resolve_overrides_fn=create_autospec(resolve_dalton_notify_overrides, return_value={}),
            resolve_targets_fn=create_autospec(resolve_dalton_notify_targets, return_value=[]),
            resolve_routes_fn=create_autospec(
                resolve_dalton_notify_routes,
                return_value={"data:softbank-nav-monitor": [target_group]},
            ),
            is_admin_fn=create_autospec(_is_admin, return_value=True),
        )
    )
    await native_started.wait()
    retry_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await retry_task

    assert len(recorded_marks) == 1
    assert recorded_marks[0]["execution_id"] == run_retry_cancel
    assert recorded_marks[0]["status"] == "pending"
    assert recorded_marks[0]["error_code"] == "delivery_uncertain"
    assert recorded_marks[0]["expected_status"] == "pending"
    assert recorded_marks[0]["expected_attempt_count"] == 3

    # -------------------------------------------------------------------------
    # 2. `dispatch_data_task_run_notification`:
    #    (a) Cancellation AFTER `post_data_task_gateway_notify` starts -> `pending/delivery_uncertain`
    #    (b) Cancellation BEFORE `post_data_task_gateway_notify` starts -> `failed/CancelledError`
    # -------------------------------------------------------------------------
    path_map = build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b")
    run_sched_cancel = str(uuid4())
    rdir = path_map.backend_run_artifacts_dir(run_sched_cancel)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "outbox.json").write_text(
        json.dumps({"feishu_message": "Scheduler cancel check"}),
        encoding="utf-8",
    )

    import src.dalton.access_tiers as access_tiers_mod

    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id",
        create_autospec(access_tiers_mod.get_primary_admin_user_id, return_value="pm-cancel-1"),
    )

    sched_started = asyncio.Event()
    sched_never_finish: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

    async def _blocking_sched_gateway(
        targets: Any,
        text: str = "",
        card: dict[str, Any] | None = None,
        *,
        images: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
        gateway_url: str | None = None,
        service_token: str | None = None,
        timeout_s: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        _ = (targets, text, card, images, run_id, gateway_url, service_token, timeout_s, http_client)
        sched_started.set()
        return await sched_never_finish

    monkeypatch.setattr(
        sched_mod,
        "post_data_task_gateway_notify",
        create_autospec(ct_mod.post_data_task_gateway_notify, side_effect=_blocking_sched_gateway),
    )

    cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    cursor.fetchone.return_value = (1,)
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.closed = False

    @asynccontextmanager
    async def _cur_cm(*_a: Any, **_kw: Any):
        yield cursor

    @asynccontextmanager
    async def _tx_cm(*_a: Any, **_kw: Any):
        yield

    conn.cursor.side_effect = _cur_cm
    conn.transaction.side_effect = _tx_cm

    recorded_marks.clear()
    sched_task = asyncio.create_task(
        sched_mod.dispatch_data_task_run_notification(
            conn,
            lock_conn=conn,
            run_id=run_sched_cancel,
            job_key="softbank-nav-monitor",
            path_map=path_map,
            evaluate_eligibility_fn=create_autospec(
                notify_dispatch_mod.evaluate_user_notify_eligibility,
                return_value=(True, None, [target_group]),
            ),
            claim_target_fn=create_autospec(
                notify_dispatch_mod.claim_target_delivery,
                return_value=True,
            ),
            post_notify_fn=sched_mod.post_data_task_gateway_notify,
            mark_target_fn=mark_spy,
            fetch_deliveries_fn=create_autospec(
                notify_dispatch_mod.fetch_execution_deliveries,
                return_value=[],
            ),
        )
    )
    await sched_started.wait()
    sched_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sched_task

    assert len(recorded_marks) == 1
    assert recorded_marks[0]["execution_id"] == run_sched_cancel
    assert recorded_marks[0]["status"] == "pending"
    assert recorded_marks[0]["error_code"] == "delivery_uncertain"
    assert recorded_marks[0]["expected_status"] == "pending"

    # (b) Cancellation BEFORE `post_data_task_gateway_notify` starts (during post-claim lock check)
    recorded_marks.clear()
    lock_calls = {"count": 0}
    pre_send_lock_entered = asyncio.Event()
    pre_send_never_finish: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def _cancel_before_send_lock(_lock_conn: Any) -> None:
        lock_calls["count"] += 1
        if lock_calls["count"] >= 3:
            pre_send_lock_entered.set()
            await pre_send_never_finish

    monkeypatch.setattr(
        sched_mod,
        "check_scheduler_lock",
        create_autospec(sched_mod.check_scheduler_lock, side_effect=_cancel_before_send_lock),
    )

    pre_send_task = asyncio.create_task(
        sched_mod.dispatch_data_task_run_notification(
            conn,
            lock_conn=conn,
            run_id=run_sched_cancel,
            job_key="softbank-nav-monitor",
            path_map=path_map,
            evaluate_eligibility_fn=create_autospec(
                notify_dispatch_mod.evaluate_user_notify_eligibility,
                return_value=(True, None, [target_group]),
            ),
            claim_target_fn=create_autospec(
                notify_dispatch_mod.claim_target_delivery,
                return_value=True,
            ),
            post_notify_fn=sched_mod.post_data_task_gateway_notify,
            mark_target_fn=mark_spy,
            fetch_deliveries_fn=create_autospec(
                notify_dispatch_mod.fetch_execution_deliveries,
                return_value=[],
            ),
        )
    )
    await pre_send_lock_entered.wait()
    pre_send_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pre_send_task

    assert len(recorded_marks) == 1
    assert recorded_marks[0]["status"] == "failed"
    assert recorded_marks[0]["error_code"] == "CancelledError"

    # -------------------------------------------------------------------------
    # 3. Stale scanner skip `UPDATE` enforces observed `attempt_count`, `updated_at`,
    #    and uncertain data-task exclusion at the SQL boundary
    # -------------------------------------------------------------------------
    executed_sql.clear()
    updated_stale = await notify_dispatch_mod.mark_target_delivery(
        run_retry_cancel,
        "feishu",
        target_group,
        status="skipped",
        reason="target_removed",
        error_code="target_removed",
        expected_status="failed",
        expected_attempt_count=2,
        expected_updated_at=observed_ts,
        exclude_uncertain_data_task=True,
    )
    assert updated_stale is True
    assert len(executed_sql) == 1
    stale_sql_str, stale_params = executed_sql[0]
    assert "status = %s" in stale_sql_str
    assert "attempt_count = %s" in stale_sql_str
    assert "updated_at = %s" in stale_sql_str
    assert "COALESCE(error_code, '') = ANY(%s)" in stale_sql_str
    assert stale_params[0] == "skipped"
    assert stale_params[1] == "target_removed"
    assert 2 in stale_params
    assert observed_ts in stale_params


@pytest.mark.asyncio
async def test_outer_mark_operational_error_and_shielded_cleanup_cancellation_propagation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    1. Transient `psycopg.OperationalError` on the first outer `mark_target_delivery` call after native `sent` or `unknown`
       in both `retry_failed_notify_deliveries` and `dispatch_data_task_run_notification` falls back to persisting
       `status='pending', error_code='delivery_uncertain'` (never `status='failed', error_code='OperationalError'`).
    2. Task cancellation arriving while `_shielded_mark_uncertain` (directly or inside `dispatch_data_task_run_notification`
       after `httpx.ReadTimeout`) is awaiting a held write waits for the shielded write to finish and then propagates `CancelledError`.
    """
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone

    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.llm.model_prefs import (
        resolve_dalton_notify_enabled,
        resolve_dalton_notify_overrides,
        resolve_dalton_notify_routes,
        resolve_dalton_notify_targets,
    )

    original_get_db_connection = notify_dispatch_mod.get_db_connection
    target_group = "feishu:chat:oc_r8_unit_group"
    observed_ts = datetime(2026, 4, 15, 11, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        dtn_db,
        "reconcile_uncertain_data_task_deliveries",
        create_autospec(dtn_db.reconcile_uncertain_data_task_deliveries, return_value=0),
    )
    monkeypatch.setattr(
        dtn_db,
        "reconcile_single_data_task_delivery_row",
        create_autospec(dtn_db.reconcile_single_data_task_delivery_row, return_value=False),
    )

    # -------------------------------------------------------------------------
    # 1. `retry_failed_notify_deliveries`: transient `psycopg.OperationalError` on first mark
    #    after native `sent` and after native `unknown` -> fallback writes `pending/delivery_uncertain`
    # -------------------------------------------------------------------------
    for mode, native_res in [
        (
            "sent",
            {
                "ok": True,
                "status_code": 200,
                "status": "sent",
                "results": [{"target": target_group, "ok": True, "status": "sent"}],
            },
        ),
        (
            "unknown",
            {
                "ok": False,
                "status_code": 200,
                "status": "unknown",
                "uncertain": True,
                "error_code": "delivery_uncertain",
                "results": [
                    {
                        "target": target_group,
                        "ok": False,
                        "status": "unknown",
                        "uncertain": True,
                        "error": "delivery_uncertain",
                    }
                ],
            },
        ),
    ]:
        exec_id = f"run-retry-operr-{mode}"
        candidate_row = {
            "execution_id": exec_id,
            "automation_id": "data:softbank-nav-monitor",
            "user_id": "pm-r8-1",
            "channel": "feishu",
            "target": target_group,
            "status": "failed",
            "attempt_count": 2,
            "error_code": "ReadTimeout",
            "updated_at": observed_ts,
            "payload_json": {
                "route_key": "data:softbank-nav-monitor",
                "text": "SoftBank NAV",
            },
            "automation_name": None,
            "automation_metadata": None,
            "data_task_enabled": True,
            "data_task_notify_enabled": True,
        }

        class _FakeCur:
            def __init__(self) -> None:
                self._last_sql = ""

            async def __aenter__(self) -> _FakeCur:
                return self

            async def __aexit__(self, *_a: Any) -> None:
                return None

            async def execute(self, sql: str, _params: Any = None) -> None:
                self._last_sql = sql

            async def fetchall(self) -> list[dict[str, Any]]:
                if "FROM dalton_notify_deliveries d" in self._last_sql:
                    return [dict(candidate_row)]
                return []

            async def fetchone(self) -> dict[str, Any] | None:
                if "RETURNING attempt_count, payload_json" in self._last_sql:
                    return {
                        "attempt_count": 3,
                        "payload_json": dict(candidate_row["payload_json"]),
                    }
                return None

        class _FakeConn:
            def cursor(self, **_kw: Any) -> _FakeCur:
                return _FakeCur()

        @asynccontextmanager
        async def _fake_conn_cm(_c: Any = None):
            yield _FakeConn()

        monkeypatch.setattr(
            notify_dispatch_mod,
            "get_db_connection",
            create_autospec(original_get_db_connection, side_effect=_fake_conn_cm),
        )

        mark_calls: list[dict[str, Any]] = []

        async def _flaky_mark(
            execution_id: str,
            channel: str,
            target: str,
            *,
            status: str,
            error_code: str | None = None,
            reason: str | None = None,
            expected_status: Any = None,
            expected_attempt_count: int | None = None,
            expected_updated_at: Any = None,
            exclude_uncertain_data_task: bool = False,
            _calls: list[dict[str, Any]] = mark_calls,
        ) -> bool:
            _calls.append(
                {
                    "execution_id": execution_id,
                    "channel": channel,
                    "target": target,
                    "status": status,
                    "error_code": error_code,
                    "reason": reason,
                    "expected_status": expected_status,
                    "expected_attempt_count": expected_attempt_count,
                    "expected_updated_at": expected_updated_at,
                    "exclude_uncertain_data_task": exclude_uncertain_data_task,
                }
            )
            if len(_calls) == 1:
                raise psycopg.OperationalError("simulated transient outer mark failure")
            return True

        async def _is_admin(_uid: str | None) -> bool:
            return True

        sent_cnt = await notify_dispatch_mod.retry_failed_notify_deliveries(
            data_task_notify_fn=create_autospec(
                ct_mod.post_data_task_gateway_notify,
                return_value=native_res,
            ),
            mark_delivery_fn=create_autospec(
                notify_dispatch_mod.mark_target_delivery,
                side_effect=_flaky_mark,
            ),
            resolve_enabled_fn=create_autospec(resolve_dalton_notify_enabled, return_value=True),
            resolve_overrides_fn=create_autospec(resolve_dalton_notify_overrides, return_value={}),
            resolve_targets_fn=create_autospec(resolve_dalton_notify_targets, return_value=[]),
            resolve_routes_fn=create_autospec(
                resolve_dalton_notify_routes,
                return_value={"data:softbank-nav-monitor": [target_group]},
            ),
            is_admin_fn=create_autospec(_is_admin, return_value=True),
        )
        assert sent_cnt == 0
        assert len(mark_calls) == 2
        assert mark_calls[1]["execution_id"] == exec_id
        assert mark_calls[1]["status"] == "pending"
        assert mark_calls[1]["error_code"] == "delivery_uncertain"
        assert mark_calls[1]["expected_status"] == "pending"
        assert mark_calls[1]["expected_attempt_count"] == 3

    # -------------------------------------------------------------------------
    # 2. `dispatch_data_task_run_notification`: transient `psycopg.OperationalError` on first mark
    #    after native `sent` and after native `unknown` -> fallback writes `pending/delivery_uncertain`
    # -------------------------------------------------------------------------
    path_map = build_path_map(host_var_dir=tmp_path / "h8", backend_var_dir=tmp_path / "b8")
    import src.dalton.access_tiers as access_tiers_mod

    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id",
        create_autospec(access_tiers_mod.get_primary_admin_user_id, return_value="pm-r8-1"),
    )
    monkeypatch.setattr(
        sched_mod,
        "check_scheduler_lock",
        create_autospec(sched_mod.check_scheduler_lock, return_value=None),
    )

    cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    cursor.fetchone.return_value = (1,)
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.closed = False

    @asynccontextmanager
    async def _cur_cm(*_a: Any, **_kw: Any):
        yield cursor

    @asynccontextmanager
    async def _tx_cm(*_a: Any, **_kw: Any):
        yield

    conn.cursor.side_effect = _cur_cm
    conn.transaction.side_effect = _tx_cm

    for mode, native_res in [
        (
            "sent",
            {
                "ok": True,
                "status_code": 200,
                "status": "sent",
                "results": [{"target": target_group, "ok": True, "status": "sent"}],
            },
        ),
        (
            "unknown",
            {
                "ok": False,
                "status_code": 200,
                "status": "unknown",
                "uncertain": True,
                "error_code": "delivery_uncertain",
                "results": [
                    {
                        "target": target_group,
                        "ok": False,
                        "status": "unknown",
                        "uncertain": True,
                        "error": "delivery_uncertain",
                    }
                ],
            },
        ),
    ]:
        sched_run_id = str(uuid4())
        rdir = path_map.backend_run_artifacts_dir(sched_run_id)
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "outbox.json").write_text(
            json.dumps({"feishu_message": "Scheduler transient mark error check"}),
            encoding="utf-8",
        )
        sched_marks: list[dict[str, Any]] = []

        async def _flaky_sched_mark(
            execution_id: str,
            channel: str,
            target: str,
            *,
            status: str,
            error_code: str | None = None,
            reason: str | None = None,
            expected_status: Any = None,
            expected_attempt_count: int | None = None,
            expected_updated_at: Any = None,
            exclude_uncertain_data_task: bool = False,
            _calls: list[dict[str, Any]] = sched_marks,
        ) -> bool:
            _ = (expected_updated_at, exclude_uncertain_data_task)
            _calls.append(
                {
                    "execution_id": execution_id,
                    "channel": channel,
                    "target": target,
                    "status": status,
                    "error_code": error_code,
                    "reason": reason,
                    "expected_status": expected_status,
                    "expected_attempt_count": expected_attempt_count,
                }
            )
            if len(_calls) == 1:
                raise psycopg.OperationalError("simulated transient scheduler mark failure")
            return True

        res_status = await sched_mod.dispatch_data_task_run_notification(
            conn,
            lock_conn=conn,
            run_id=sched_run_id,
            job_key="softbank-nav-monitor",
            path_map=path_map,
            evaluate_eligibility_fn=create_autospec(
                notify_dispatch_mod.evaluate_user_notify_eligibility,
                return_value=(True, None, [target_group]),
            ),
            claim_target_fn=create_autospec(
                notify_dispatch_mod.claim_target_delivery,
                return_value=True,
            ),
            post_notify_fn=create_autospec(
                ct_mod.post_data_task_gateway_notify,
                return_value=native_res,
            ),
            mark_target_fn=create_autospec(
                notify_dispatch_mod.mark_target_delivery,
                side_effect=_flaky_sched_mark,
            ),
            fetch_deliveries_fn=create_autospec(
                notify_dispatch_mod.fetch_execution_deliveries,
                return_value=[],
            ),
        )
        assert res_status == "pending_dispatch"
        assert len(sched_marks) == 2
        assert sched_marks[1]["execution_id"] == sched_run_id
        assert sched_marks[1]["status"] == "pending"
        assert sched_marks[1]["error_code"] == "delivery_uncertain"
        assert sched_marks[1]["expected_status"] == "pending"

    # -------------------------------------------------------------------------
    # 3. `dispatch_data_task_run_notification`: native sender raises `httpx.ReadTimeout`,
    #    uncertain-state write is held by an event, caller task is cancelled while awaiting
    #    `_shielded_mark_uncertain`, then write is released -> write completes AND
    #    `asyncio.CancelledError` is propagated to caller!
    # -------------------------------------------------------------------------
    timeout_cancel_run = str(uuid4())
    tc_dir = path_map.backend_run_artifacts_dir(timeout_cancel_run)
    tc_dir.mkdir(parents=True, exist_ok=True)
    (tc_dir / "outbox.json").write_text(
        json.dumps({"feishu_message": "ReadTimeout then cancel during cleanup"}),
        encoding="utf-8",
    )

    write_entered = asyncio.Event()
    release_write = asyncio.Event()
    cleanup_completed: list[dict[str, Any]] = []

    async def _held_uncertain_mark(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> bool:
        _ = (expected_updated_at, exclude_uncertain_data_task)
        write_entered.set()
        await release_write.wait()
        cleanup_completed.append(
            {
                "execution_id": execution_id,
                "channel": channel,
                "target": target,
                "status": status,
                "error_code": error_code,
                "reason": reason,
                "expected_status": expected_status,
                "expected_attempt_count": expected_attempt_count,
            }
        )
        return True

    tc_task = asyncio.create_task(
        sched_mod.dispatch_data_task_run_notification(
            conn,
            lock_conn=conn,
            run_id=timeout_cancel_run,
            job_key="softbank-nav-monitor",
            path_map=path_map,
            evaluate_eligibility_fn=create_autospec(
                notify_dispatch_mod.evaluate_user_notify_eligibility,
                return_value=(True, None, [target_group]),
            ),
            claim_target_fn=create_autospec(
                notify_dispatch_mod.claim_target_delivery,
                return_value=True,
            ),
            post_notify_fn=create_autospec(
                ct_mod.post_data_task_gateway_notify,
                side_effect=httpx.ReadTimeout("gateway read timed out"),
            ),
            mark_target_fn=create_autospec(
                notify_dispatch_mod.mark_target_delivery,
                side_effect=_held_uncertain_mark,
            ),
            fetch_deliveries_fn=create_autospec(
                notify_dispatch_mod.fetch_execution_deliveries,
                return_value=[],
            ),
        )
    )
    await write_entered.wait()
    tc_task.cancel()
    await asyncio.sleep(0)
    # Write is still shielded and waiting for `release_write`
    assert cleanup_completed == []
    release_write.set()
    with pytest.raises(asyncio.CancelledError):
        await tc_task

    assert len(cleanup_completed) == 1
    assert cleanup_completed[0]["execution_id"] == timeout_cancel_run
    assert cleanup_completed[0]["status"] == "pending"
    assert cleanup_completed[0]["error_code"] == "delivery_uncertain"
    assert cleanup_completed[0]["expected_status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_count", [0, 1, 2])
async def test_notification_mark_deadline_bounds_async_cancellation_cleanup(
    cancel_count: int,
) -> None:
    started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    writes: list[asyncio.Task[Any]] = []

    async def write_with_async_cleanup() -> None:
        task = asyncio.current_task()
        assert task is not None
        writes.append(task)
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cleanup_started.set()
            await release_cleanup.wait()
            raise RuntimeError("Synthetic cleanup failure")

    caller = asyncio.create_task(
        notify_dispatch_mod._run_shielded_mark(
            write_with_async_cleanup(), timeout_s=0.1
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        for _ in range(cancel_count):
            caller.cancel()
            await asyncio.sleep(0)
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        completed, _ = await asyncio.wait({caller}, timeout=0.2)
        assert caller in completed
        if cancel_count:
            with pytest.raises(asyncio.CancelledError):
                caller.result()
        else:
            assert caller.result() is None
        assert not writes[0].done()
        assert writes[0] in notify_dispatch_mod._pending_mark_cleanup
    finally:
        release_cleanup.set()
        if not caller.done():
            caller.cancel()
        completed, pending = await asyncio.wait({caller, *writes}, timeout=1)
        assert not pending
        for task in completed:
            if not task.cancelled():
                task.exception()
        await asyncio.sleep(0)
    assert all(task not in notify_dispatch_mod._pending_mark_cleanup for task in writes)


@pytest.mark.asyncio
async def test_reconcile_and_retry_recover_completed_items_with_null_error_code_or_attempts_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    1. `pending / error_code=None / attempt_count=3` with all original-identity items `sent` recovers
       outer `sent` (`error_code=None`, `attempt_count=3`) and run `dispatched` via both
       `reconcile_uncertain_data_task_deliveries` and `retry_failed_notify_deliveries` (including its
       pre-exhaustion / pre-revocation check) with 0 send calls.
    2. Incomplete items (`in_flight`) do not recover and transition to `failed / attempts_exhausted`
       on stale retry; when those original-identity items subsequently become `sent`, reconciliation
       recovers outer `sent` (`error_code=None`, `attempt_count=3`) and run `dispatched`.
    3. Wrong recipient identity or partial item completion never recovers `sent`.
    """
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone

    from src.dalton.llm.model_prefs import (
        resolve_dalton_notify_enabled,
        resolve_dalton_notify_overrides,
        resolve_dalton_notify_routes,
        resolve_dalton_notify_targets,
    )

    run_ready = str(uuid4())
    run_late = str(uuid4())
    owner_uid = "pm-rec-a"
    orig_recipient = "ou_orig_rec_a"
    wrong_recipient = "ou_wrong_rec_b"
    target = "feishu:@me"
    observed_ts = datetime(2026, 4, 15, 12, 0, tzinfo=timezone.utc)

    def _make_keys(rid: str, rec: str) -> list[str]:
        return [
            dtn_db.build_data_task_item_delivery_key(
                run_id=rid,
                platform="feishu",
                recipient_id=rec,
                item_index=0,
            ),
            dtn_db.build_data_task_item_delivery_key(
                run_id=rid,
                platform="feishu",
                recipient_id=rec,
                item_index=1,
            ),
        ]

    ready_keys = _make_keys(run_ready, orig_recipient)
    late_keys = _make_keys(run_late, orig_recipient)
    wrong_late_keys = _make_keys(run_late, wrong_recipient)

    ready_meta = dtn_db.build_reconcile_identity_metadata(
        platform="feishu",
        recipient_id=orig_recipient,
        canonical_target_address=target,
        delivery_keys=ready_keys,
    )
    late_meta = dtn_db.build_reconcile_identity_metadata(
        platform="feishu",
        recipient_id=orig_recipient,
        canonical_target_address=target,
        delivery_keys=late_keys,
    )

    outer_rows: dict[str, dict[str, Any]] = {
        run_ready: {
            "execution_id": run_ready,
            "automation_id": "data:softbank-nav-monitor",
            "user_id": owner_uid,
            "channel": "feishu",
            "target": target,
            "status": "pending",
            "attempt_count": 3,
            "error_code": None,
            "updated_at": observed_ts,
            "payload_json": {
                "route_key": "data:softbank-nav-monitor",
                "text": "Ready report",
                **ready_meta,
            },
            "automation_name": None,
            "automation_metadata": None,
            "data_task_enabled": False,
            "data_task_notify_enabled": False,
        },
        run_late: {
            "execution_id": run_late,
            "automation_id": "data:softbank-nav-monitor",
            "user_id": owner_uid,
            "channel": "feishu",
            "target": target,
            "status": "pending",
            "attempt_count": 3,
            "error_code": None,
            "updated_at": observed_ts,
            "payload_json": {
                "route_key": "data:softbank-nav-monitor",
                "text": "Late report",
                **late_meta,
            },
            "automation_name": None,
            "automation_metadata": None,
            "data_task_enabled": True,
            "data_task_notify_enabled": True,
        },
    }
    run_notify_status: dict[str, str] = {
        run_ready: "pending_dispatch",
        run_late: "pending_dispatch",
    }
    channel_items: dict[str, dict[str, Any]] = {
        ready_keys[0]: {
            "delivery_key": ready_keys[0],
            "run_id": run_ready,
            "user_id": owner_uid,
            "platform": "feishu",
            "target_address": target,
            "status": "sent",
        },
        ready_keys[1]: {
            "delivery_key": ready_keys[1],
            "run_id": run_ready,
            "user_id": owner_uid,
            "platform": "feishu",
            "target_address": target,
            "status": "sent",
        },
        late_keys[0]: {
            "delivery_key": late_keys[0],
            "run_id": run_late,
            "user_id": owner_uid,
            "platform": "feishu",
            "target_address": target,
            "status": "sent",
        },
        late_keys[1]: {
            "delivery_key": late_keys[1],
            "run_id": run_late,
            "user_id": owner_uid,
            "platform": "feishu",
            "target_address": target,
            "status": "in_flight",
        },
        wrong_late_keys[0]: {
            "delivery_key": wrong_late_keys[0],
            "run_id": run_late,
            "user_id": owner_uid,
            "platform": "feishu",
            "target_address": target,
            "status": "sent",
        },
        wrong_late_keys[1]: {
            "delivery_key": wrong_late_keys[1],
            "run_id": run_late,
            "user_id": owner_uid,
            "platform": "feishu",
            "target_address": target,
            "status": "sent",
        },
    }

    class _FakeCursor:
        def __init__(self) -> None:
            self.rowcount = 0
            self._rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            norm = " ".join(sql.split())
            self.rowcount = 0
            self._rows = []
            if "SELECT deleted_at" in norm and "FROM dalton_data_task_defs" in norm:
                # The data task exists and is not deleted, so retry continues.
                self._rows = [{"deleted_at": None}]
                return
            if "FROM dalton_notify_deliveries d" in norm and "ORDER BY" in norm:
                if "LEFT JOIN automations a" in norm:
                    # `retry_failed_notify_deliveries` candidate scan
                    self._rows = [
                        dict(r)
                        for r in outer_rows.values()
                        if r["status"] in ("pending", "failed")
                    ]
                else:
                    # `reconcile_uncertain_data_task_deliveries` candidate scan
                    assert "d.error_code IS NULL" in norm
                    assert "attempts_exhausted" in norm
                    uncertain_set = set(params[0]) if params else set()
                    for r in outer_rows.values():
                        st = r["status"]
                        ec = r["error_code"] or ""
                        if (
                            st == "pending"
                            and (r["error_code"] is None or ec == "" or ec in uncertain_set)
                        ) or (st == "failed" and ec == "attempts_exhausted"):
                            self._rows.append(dict(r))
            elif "FROM dalton_channel_deliveries" in norm and "WHERE delivery_key = ANY" in norm:
                keys_req, r_id, u_id, plat, tgt_addr = params
                self._rows = [
                    {"delivery_key": k, "status": channel_items[k]["status"]}
                    for k in keys_req
                    if k in channel_items
                    and channel_items[k]["run_id"] == r_id
                    and channel_items[k]["user_id"] == u_id
                    and channel_items[k]["platform"] == plat
                    and channel_items[k]["target_address"] == tgt_addr
                ]
            elif norm.startswith("UPDATE dalton_notify_deliveries SET status = 'sent'"):
                exec_id = params[0]
                row = outer_rows.get(exec_id)
                if row is not None:
                    if "status IN ('pending', 'failed')" in norm:
                        can_update = row["status"] in ("pending", "failed")
                    else:
                        assert "error_code IS NULL" in norm
                        assert "attempts_exhausted" in norm
                        uncertain_set = set(params[3])
                        ec = row["error_code"] or ""
                        can_update = (
                            row["status"] == "pending"
                            and (row["error_code"] is None or ec == "" or ec in uncertain_set)
                        ) or (row["status"] == "failed" and ec == "attempts_exhausted")
                    if can_update:
                        row["status"] = "sent"
                        row["error_code"] = None
                        self.rowcount = 1
            elif norm.startswith("UPDATE dalton_data_task_runs r SET notify_status = 'dispatched'"):
                assert "{writeback_status}" in norm
                assert '"pending"' in norm
                assert "IS DISTINCT FROM 'done'" in norm
                r_id = params[0]
                if (
                    run_notify_status.get(r_id) == "pending_dispatch"
                    and outer_rows[r_id]["status"] == "sent"
                ):
                    run_notify_status[r_id] = "dispatched"
                    self.rowcount = 1
            elif norm.startswith("UPDATE dalton_notify_deliveries SET status = 'failed', error_code = 'attempts_exhausted'"):
                exec_id = params[0]
                row = outer_rows.get(exec_id)
                if row is not None and row["status"] == "pending" and row["attempt_count"] >= 3:
                    row["status"] = "failed"
                    row["error_code"] = "attempts_exhausted"
                    self.rowcount = 1

        async def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _FakeConn:
        def cursor(self, **_kw: Any) -> _FakeCursor:
            return _FakeCursor()

        @asynccontextmanager
        async def transaction(self):
            yield

    @asynccontextmanager
    async def _fake_db_conn(_c: Any = None):
        yield _FakeConn()

    for mod in (dtn_db, notify_dispatch_mod):
        monkeypatch.setattr(
            mod,
            "get_db_connection",
            create_autospec(mod.get_db_connection, side_effect=_fake_db_conn),
        )

    send_spy = create_autospec(ct_mod.post_data_task_gateway_notify)

    async def _is_admin(_uid: str | None) -> bool:
        return True

    # 1. `retry_failed_notify_deliveries` recovers `run_ready` (`pending/None/3`, items `sent`) to `sent` + `dispatched`
    #    with 0 send calls, while transitioning incomplete `run_late` (`pending/None/3`, item 1 `in_flight`) to `failed/attempts_exhausted`
    reconciled_via_retry = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=send_spy,
        resolve_enabled_fn=create_autospec(resolve_dalton_notify_enabled, return_value=True),
        resolve_overrides_fn=create_autospec(resolve_dalton_notify_overrides, return_value={}),
        resolve_targets_fn=create_autospec(resolve_dalton_notify_targets, return_value=[]),
        resolve_routes_fn=create_autospec(resolve_dalton_notify_routes, return_value={}),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
    )
    assert reconciled_via_retry == 1
    assert send_spy.call_count == 0
    assert outer_rows[run_ready]["status"] == "sent"
    assert outer_rows[run_ready]["error_code"] is None
    assert outer_rows[run_ready]["attempt_count"] == 3
    assert run_notify_status[run_ready] == "dispatched"

    # Incomplete `run_late` was NOT falsely recovered by `wrong_recipient`'s `sent` rows, and is now `failed/attempts_exhausted`
    assert outer_rows[run_late]["status"] == "failed"
    assert outer_rows[run_late]["error_code"] == "attempts_exhausted"
    assert outer_rows[run_late]["attempt_count"] == 3
    assert run_notify_status[run_late] == "pending_dispatch"

    # 2. Also verify per-row pre-exhaustion/pre-revocation recovery inside `retry_failed_notify_deliveries`
    #    when top-of-function `reconcile_data_tasks_fn` returns 0 (simulating completion right before candidate check)
    outer_rows[run_ready]["status"] = "pending"
    outer_rows[run_ready]["error_code"] = None
    run_notify_status[run_ready] = "pending_dispatch"

    async def _noop_top_reconcile(**_kw: Any) -> int:
        return 0

    per_row_recovered = await notify_dispatch_mod.retry_failed_notify_deliveries(
        reconcile_data_tasks_fn=_noop_top_reconcile,
        data_task_notify_fn=send_spy,
        resolve_enabled_fn=create_autospec(resolve_dalton_notify_enabled, return_value=False),
        resolve_overrides_fn=create_autospec(resolve_dalton_notify_overrides, return_value={}),
        resolve_targets_fn=create_autospec(resolve_dalton_notify_targets, return_value=[]),
        resolve_routes_fn=create_autospec(resolve_dalton_notify_routes, return_value={}),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
    )
    assert per_row_recovered == 1
    assert send_spy.call_count == 0
    assert outer_rows[run_ready]["status"] == "sent"
    assert outer_rows[run_ready]["error_code"] is None
    assert run_notify_status[run_ready] == "dispatched"

    # 3. Late completion of `run_late`'s second item (`late_keys[1] -> 'sent'`) recovers `failed/attempts_exhausted`
    #    to `sent` (`error_code=None`, `attempt_count=3`) and run `dispatched` with 0 send calls!
    channel_items[late_keys[1]]["status"] = "sent"
    late_reconciled = await dtn_db.reconcile_uncertain_data_task_deliveries(limit=10)
    assert late_reconciled == 1
    assert send_spy.call_count == 0
    assert outer_rows[run_late]["status"] == "sent"
    assert outer_rows[run_late]["error_code"] is None
    assert outer_rows[run_late]["attempt_count"] == 3
    assert run_notify_status[run_late] == "dispatched"


@pytest.mark.asyncio
async def test_claim_target_delivery_with_attempt_and_scheduler_expected_attempt_count_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    1. `claim_target_delivery_with_attempt` and `claim_target_delivery` share the single atomic
       `INSERT ... ON CONFLICT ... RETURNING delivery_id, attempt_count` query (no unlocked SELECT),
       returning `(True, 1)` on initial claim, `(True, 2)` on failed re-claim, `(False, None)` on
       competing claim failure, and `bool` for legacy callers.
    2. `dispatch_data_task_run_notification` passes each target's atomically claimed `expected_attempt_count`
       across `not allowed`, `recipient_identity_conflict`, `skipped`, `pending/uncertain`, `sent`, `failed`,
       `except Exception`, and `except asyncio.CancelledError`.
    3. When `dispatch_data_task_run_notification` is cancelled while `_shielded_mark_failed` is awaiting its
       already-committed failure write (`expected_attempt_count=2`) and a new retry claims `attempt_count=3`,
       the old scheduler does NOT perform a duplicate `CancelledError` write and cannot overwrite `attempt_count=3`.
    """
    from contextlib import asynccontextmanager

    from src.dalton.data_jobs import scheduler as sched_mod

    # -------------------------------------------------------------------------
    # 1. `claim_target_delivery_with_attempt` & `claim_target_delivery` SQL and return shapes
    # -------------------------------------------------------------------------
    executed_claim_sql: list[str] = []
    returning_queue: list[tuple[Any, ...] | None] = [
        ("deliv-1", 1),
        ("deliv-1", 2),
        None,
        ("deliv-2", 1),
        None,
        ("deliv-3", 2),
    ]

    class _ClaimCur:
        async def __aenter__(self) -> _ClaimCur:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, sql: str, _params: Any = None) -> None:
            executed_claim_sql.append(" ".join(sql.split()))

        async def fetchone(self) -> tuple[Any, ...] | None:
            return returning_queue.pop(0) if returning_queue else None

    class _ClaimConn:
        def cursor(self, **_kw: Any) -> _ClaimCur:
            return _ClaimCur()

    @asynccontextmanager
    async def _claim_conn_cm(_c: Any = None):
        yield _ClaimConn()

    monkeypatch.setattr(
        notify_dispatch_mod,
        "get_db_connection",
        create_autospec(notify_dispatch_mod.get_db_connection, side_effect=_claim_conn_cm),
    )

    assert (
        await notify_dispatch_mod.claim_target_delivery_with_attempt(
            "exec-c1", "feishu", "feishu:@me", user_id="u-1", automation_id="data:sb"
        )
        == (True, 1)
    )
    assert (
        await notify_dispatch_mod.claim_target_delivery_with_attempt(
            "exec-c1", "feishu", "feishu:@me", user_id="u-1", automation_id="data:sb"
        )
        == (True, 2)
    )
    assert (
        await notify_dispatch_mod.claim_target_delivery_with_attempt(
            "exec-c1", "feishu", "feishu:@me", user_id="u-1", automation_id="data:sb"
        )
        == (False, None)
    )
    assert (
        await notify_dispatch_mod.claim_target_delivery(
            "exec-c2", "feishu", "feishu:@me", user_id="u-1", automation_id="data:sb"
        )
        is True
    )
    assert (
        await notify_dispatch_mod.claim_target_delivery(
            "exec-c2", "feishu", "feishu:@me", user_id="u-1", automation_id="data:sb"
        )
        is False
    )
    assert (
        await notify_dispatch_mod.claim_target_delivery(
            "exec-c3",
            "feishu",
            "feishu:@me",
            user_id="u-1",
            automation_id="data:sb",
            return_attempt_count=True,
        )
        == (True, 2)
    )
    assert len(executed_claim_sql) == 6
    for q in executed_claim_sql:
        assert "RETURNING delivery_id, attempt_count" in q
        assert not q.upper().startswith("SELECT ")

    # -------------------------------------------------------------------------
    # 2. `dispatch_data_task_run_notification` passes per-target `expected_attempt_count`
    # -------------------------------------------------------------------------
    path_map = build_path_map(host_var_dir=tmp_path / "hb", backend_var_dir=tmp_path / "bb")
    from src.dalton import access_tiers as access_tiers_mod

    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id",
        create_autospec(access_tiers_mod.get_primary_admin_user_id, return_value="pm-b-1"),
    )
    monkeypatch.setattr(
        sched_mod,
        "check_scheduler_lock",
        create_autospec(sched_mod.check_scheduler_lock, return_value=None),
    )

    cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    cursor.fetchone.return_value = (1,)
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.closed = False

    @asynccontextmanager
    async def _cur_cm(*_a: Any, **_kw: Any):
        yield cursor

    @asynccontextmanager
    async def _tx_cm(*_a: Any, **_kw: Any):
        yield

    conn.cursor.side_effect = _cur_cm
    conn.transaction.side_effect = _tx_cm

    run_multi = str(uuid4())
    rdir_multi = path_map.backend_run_artifacts_dir(run_multi)
    rdir_multi.mkdir(parents=True, exist_ok=True)
    (rdir_multi / "outbox.json").write_text(
        json.dumps({"feishu_message": "Multi-target attempt count check"}),
        encoding="utf-8",
    )

    tgt_a = "feishu:chat:oc_target_a"
    tgt_b = "feishu:chat:oc_target_b"
    tgt_c = "feishu:chat:oc_target_c"
    attempt_map = {tgt_a: 1, tgt_b: 2, tgt_c: 3}
    recorded_marks: list[dict[str, Any]] = []

    async def _claim_by_target(
        execution_id: str,
        channel: str,
        target: str,
        *,
        user_id: str = "",
        automation_id: str | None = None,
        payload: dict | None = None,
        stale_pending_minutes: int = 10,
        return_attempt_count: bool = False,
    ) -> bool | tuple[bool, int | None]:
        _ = (execution_id, channel, user_id, automation_id, payload, stale_pending_minutes)
        att = attempt_map[target]
        return (True, att) if return_attempt_count else True

    async def _record_mark(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> bool:
        _ = (expected_updated_at, exclude_uncertain_data_task)
        recorded_marks.append(
            {
                "execution_id": execution_id,
                "channel": channel,
                "target": target,
                "status": status,
                "error_code": error_code,
                "reason": reason,
                "expected_status": expected_status,
                "expected_attempt_count": expected_attempt_count,
            }
        )
        return True

    async def _multi_post(
        targets: Any,
        text: str = "",
        card: dict[str, Any] | None = None,
        *,
        images: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
        gateway_url: str | None = None,
        service_token: str | None = None,
        timeout_s: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> dict[str, Any]:
        _ = (text, card, images, run_id, gateway_url, service_token, timeout_s, http_client)
        tgt = targets[0]
        if tgt == tgt_a:
            return {
                "ok": True,
                "status": "sent",
                "results": [{"target": tgt_a, "ok": True, "status": "sent"}],
            }
        if tgt == tgt_b:
            return {
                "ok": False,
                "status": "failed",
                "results": [
                    {
                        "target": tgt_b,
                        "ok": False,
                        "status": "failed",
                        "error_code": "synthetic_retryable",
                    }
                ],
            }
        return {
            "ok": True,
            "status": "skipped",
            "results": [
                {
                    "target": tgt_c,
                    "ok": True,
                    "skipped": True,
                    "reason": "no_changes",
                }
            ],
        }

    await sched_mod.dispatch_data_task_run_notification(
        conn,
        lock_conn=conn,
        run_id=run_multi,
        job_key="softbank-nav-monitor",
        path_map=path_map,
        evaluate_eligibility_fn=create_autospec(
            notify_dispatch_mod.evaluate_user_notify_eligibility,
            return_value=(True, None, [tgt_a, tgt_b, tgt_c]),
        ),
        claim_target_fn=create_autospec(
            notify_dispatch_mod.claim_target_delivery,
            side_effect=_claim_by_target,
        ),
        post_notify_fn=create_autospec(
            ct_mod.post_data_task_gateway_notify,
            side_effect=_multi_post,
        ),
        mark_target_fn=create_autospec(
            notify_dispatch_mod.mark_target_delivery,
            side_effect=_record_mark,
        ),
        fetch_deliveries_fn=create_autospec(
            notify_dispatch_mod.fetch_execution_deliveries,
            return_value=[],
        ),
    )

    assert [
        (m["target"], m["status"], m["error_code"], m["expected_attempt_count"])
        for m in recorded_marks
    ] == [
        (tgt_a, "sent", None, 1),
        (tgt_b, "failed", "synthetic_retryable", 2),
        (tgt_c, "skipped", "no_changes", 3),
    ]

    # Also verify `not allowed` branch passes `expected_attempt_count`
    recorded_marks.clear()
    await sched_mod.dispatch_data_task_run_notification(
        conn,
        lock_conn=conn,
        run_id=run_multi,
        job_key="softbank-nav-monitor",
        path_map=path_map,
        evaluate_eligibility_fn=create_autospec(
            notify_dispatch_mod.evaluate_user_notify_eligibility,
            return_value=(False, "toggle_off", [tgt_b]),
        ),
        claim_target_fn=create_autospec(
            notify_dispatch_mod.claim_target_delivery,
            side_effect=_claim_by_target,
        ),
        post_notify_fn=create_autospec(ct_mod.post_data_task_gateway_notify),
        mark_target_fn=create_autospec(
            notify_dispatch_mod.mark_target_delivery,
            side_effect=_record_mark,
        ),
        fetch_deliveries_fn=create_autospec(
            notify_dispatch_mod.fetch_execution_deliveries,
            return_value=[],
        ),
    )
    assert [
        (m["target"], m["status"], m["error_code"], m["expected_attempt_count"])
        for m in recorded_marks
    ] == [(tgt_b, "skipped", "toggle_off", 2)]

    # -------------------------------------------------------------------------
    # 3. `scheduler_cancel_with_new_retry` race:
    #    Scheduler commits `failed` (`expected_attempt_count=2`), gets cancelled while
    #    `_shielded_mark_failed` is still awaiting return, and retry advances row to `attempt_count=3, status='pending'`.
    #    Old scheduler does NOT perform a duplicate `CancelledError` write and leaves `attempt_count=3` intact.
    # -------------------------------------------------------------------------
    race_state = {"attempt_count": 2, "status": "pending", "error_code": None}
    race_marks: list[dict[str, Any]] = []
    first_failed_written = asyncio.Event()
    release_failed_write = asyncio.Event()

    async def _coordinated_race_mark(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        reason: str | None = None,
        expected_status: Any = None,
        expected_attempt_count: int | None = None,
        expected_updated_at: Any = None,
        exclude_uncertain_data_task: bool = False,
    ) -> bool:
        _ = (execution_id, channel, target, reason, expected_updated_at, exclude_uncertain_data_task)
        updated = (
            (expected_status is None or race_state["status"] == expected_status)
            and (
                expected_attempt_count is None
                or race_state["attempt_count"] == expected_attempt_count
            )
        )
        if updated:
            race_state["status"] = status
            race_state["error_code"] = error_code
        race_marks.append(
            {
                "status": status,
                "error_code": error_code,
                "expected_attempt_count": expected_attempt_count,
                "updated": updated,
            }
        )
        if status == "failed" and not first_failed_written.is_set():
            first_failed_written.set()
            await release_failed_write.wait()
        return updated

    race_task = asyncio.create_task(
        sched_mod.dispatch_data_task_run_notification(
            conn,
            lock_conn=conn,
            run_id=run_multi,
            job_key="softbank-nav-monitor",
            path_map=path_map,
            evaluate_eligibility_fn=create_autospec(
                notify_dispatch_mod.evaluate_user_notify_eligibility,
                return_value=(True, None, [tgt_b]),
            ),
            claim_target_fn=create_autospec(
                notify_dispatch_mod.claim_target_delivery,
                side_effect=_claim_by_target,
            ),
            post_notify_fn=create_autospec(
                ct_mod.post_data_task_gateway_notify,
                side_effect=_multi_post,
            ),
            mark_target_fn=create_autospec(
                notify_dispatch_mod.mark_target_delivery,
                side_effect=_coordinated_race_mark,
            ),
            fetch_deliveries_fn=create_autospec(
                notify_dispatch_mod.fetch_execution_deliveries,
                return_value=[],
            ),
        )
    )
    await first_failed_written.wait()
    assert race_state == {
        "attempt_count": 2,
        "status": "failed",
        "error_code": "synthetic_retryable",
    }
    # Cancel scheduler while `_shielded_mark_failed` is still awaiting return, and simulate retry claiming attempt 3
    race_task.cancel()
    await asyncio.sleep(0)
    race_state.update({"attempt_count": 3, "status": "pending", "error_code": None})
    release_failed_write.set()
    with pytest.raises(asyncio.CancelledError):
        await race_task

    assert race_marks == [
        {
            "status": "failed",
            "error_code": "synthetic_retryable",
            "expected_attempt_count": 2,
            "updated": True,
        }
    ]
    assert race_state == {
        "attempt_count": 3,
        "status": "pending",
        "error_code": None,
    }


@pytest.mark.asyncio
async def test_retry_remaining_budget_and_native_request_timeout_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Stage C retry remaining-budget guards, native `timeout_s` propagation, and `preflight.decide` headroom:
    1. Eligibility resolution consumes remaining budget: row is not claimed, transport is not called, `attempt_count` unchanged.
    2. DB claim consumes remaining budget: transport is not called (`native_send_started` stays False), row is restored to
       retryable `failed` with `attempt_count - 1` (never left `uncertain` or `attempts_exhausted`, including on attempt 3),
       and conditional recovery never overwrites a newer `attempt_count = 3`.
    3. Real `post_data_task_gateway_notify` + synthetic `ConnectTimeout`: receives `timeout_s` budget, completes `ConnectTimeout`
       classification without outer 0.1s preemption, and persists retryable `failed` (`error_code='ConnectTimeout'`).
    4. Real `post_data_task_gateway_notify` + synthetic `ReadTimeout` or explicit `unknown`: persists `pending/delivery_uncertain`
       and is excluded from auto-resend.
    5. `preflight.decide` passes `max_duration_s=26.0` inside `timeout=30.0`, leaving 4.0s headroom for DB finalization.
    """
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone

    from src.dalton.autonomy import preflight as preflight_mod
    from src.dalton.llm.model_prefs import (
        resolve_dalton_notify_enabled,
        resolve_dalton_notify_overrides,
        resolve_dalton_notify_routes,
        resolve_dalton_notify_targets,
    )

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setattr(
        dtn_db,
        "reconcile_uncertain_data_task_deliveries",
        create_autospec(
            dtn_db.reconcile_uncertain_data_task_deliveries, return_value=0
        ),
    )
    monkeypatch.setattr(
        dtn_db,
        "reconcile_single_data_task_delivery_row",
        create_autospec(
            dtn_db.reconcile_single_data_task_delivery_row, return_value=False
        ),
    )

    from types import SimpleNamespace

    clock = {"t": 1000.0}
    monkeypatch.setattr(
        notify_dispatch_mod,
        "time",
        SimpleNamespace(monotonic=lambda: clock["t"]),
    )

    observed_ts = datetime(2026, 4, 15, 13, 0, tzinfo=timezone.utc)
    target = "feishu:@me"
    run_id = str(uuid4())

    db_row: dict[str, Any] = {
        "execution_id": run_id,
        "automation_id": "data:softbank-nav-monitor",
        "user_id": "pm-budget-1",
        "channel": "feishu",
        "target": target,
        "status": "failed",
        "attempt_count": 1,
        "error_code": "ConnectError",
        "updated_at": observed_ts,
        "payload_json": {
            "route_key": "data:softbank-nav-monitor",
            "text": "SoftBank NAV",
        },
        "automation_name": None,
        "automation_metadata": None,
        "data_task_enabled": True,
        "data_task_notify_enabled": True,
    }
    executed_sql: list[tuple[str, Any]] = []
    advance_clock_on_claim_to: float | None = None
    concurrent_attempt_on_release: int | None = None

    class _BudgetCursor:
        def __init__(self) -> None:
            self.rowcount = 0
            self._claimed_row: dict[str, Any] | None = None
            self._select_rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> _BudgetCursor:
            return self

        async def __aexit__(self, *_a: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            norm = " ".join(sql.split())
            executed_sql.append((norm, params))
            self._claimed_row = None
            self._select_rows = []
            self.rowcount = 0
            if "SELECT d.execution_id" in norm:
                is_uncertain = (
                    db_row["status"] == "pending"
                    and db_row["error_code"] == "delivery_uncertain"
                )
                if not is_uncertain and (
                    (db_row["status"] == "failed" and db_row["attempt_count"] < 3)
                    or db_row["status"] == "pending"
                ):
                    self._select_rows = [dict(db_row)]
            elif "RETURNING attempt_count, payload_json" in norm:
                db_row["status"] = "pending"
                db_row["attempt_count"] = int(db_row["attempt_count"]) + 1
                self.rowcount = 1
                self._claimed_row = {
                    "attempt_count": db_row["attempt_count"],
                    "payload_json": dict(db_row["payload_json"]),
                }
                if advance_clock_on_claim_to is not None:
                    clock["t"] = advance_clock_on_claim_to
            elif "attempt_count = GREATEST(0, attempt_count - 1)" in norm:
                if concurrent_attempt_on_release is not None:
                    db_row["attempt_count"] = concurrent_attempt_on_release
                expected_att = int(params[-1])
                uncertain_list = params[4] if len(params) > 5 else []
                if (
                    db_row["status"] == "pending"
                    and (db_row["error_code"] or "") not in uncertain_list
                    and int(db_row["attempt_count"]) == expected_att
                ):
                    db_row["status"] = "failed"
                    db_row["error_code"] = params[0]
                    db_row["attempt_count"] = max(
                        0, int(db_row["attempt_count"]) - 1
                    )
                    self.rowcount = 1
            elif "UPDATE dalton_notify_deliveries SET status = %s" in norm:
                new_status = params[0]
                new_code = params[1]
                expected_att = int(params[-1])
                if (
                    db_row["status"] == "pending"
                    and int(db_row["attempt_count"]) == expected_att
                ):
                    db_row["status"] = new_status
                    db_row["error_code"] = new_code
                    self.rowcount = 1

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._select_rows)

        async def fetchone(self) -> dict[str, Any] | None:
            return self._claimed_row

    class _BudgetConn:
        def cursor(self, **_kw: Any) -> _BudgetCursor:
            return _BudgetCursor()

    @asynccontextmanager
    async def _budget_conn_cm(_c: Any = None):
        yield _BudgetConn()

    monkeypatch.setattr(
        notify_dispatch_mod,
        "get_db_connection",
        create_autospec(
            notify_dispatch_mod.get_db_connection, side_effect=_budget_conn_cm
        ),
    )

    async def _is_admin(_uid: str | None) -> bool:
        return True

    # -------------------------------------------------------------------------
    # 1. Eligibility resolution consumes remaining budget (e.g. 29.95s of 30.0s):
    #    No DB claim, no transport call, `attempt_count` stays 1 and `status` stays 'failed'.
    # -------------------------------------------------------------------------
    clock["t"] = 1000.0
    executed_sql.clear()

    async def _slow_routes(_uid: str | None) -> dict[str, list[str]]:
        clock["t"] = 1029.95
        return {"data:softbank-nav-monitor": [target]}

    transport_spy = create_autospec(ct_mod.post_data_task_gateway_notify)
    sent_1 = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=transport_spy,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=[target]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes, side_effect=_slow_routes
        ),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
        max_duration_s=30.0,
    )
    assert sent_1 == 0
    transport_spy.assert_not_awaited()
    assert not any(
        "RETURNING attempt_count" in q for q, _ in executed_sql
    )
    assert db_row["status"] == "failed"
    assert db_row["error_code"] == "ConnectError"
    assert db_row["attempt_count"] == 1

    # -------------------------------------------------------------------------
    # 1b. R13 (Codex #4 / Grok med): Remaining budget 200s (< 244s) MUST NOT claim!
    # -------------------------------------------------------------------------
    clock["t"] = 1500.0
    db_row.update(
        {
            "status": "failed",
            "attempt_count": 1,
            "error_code": "ConnectError",
        }
    )
    executed_sql.clear()

    async def _routes_leaving_200s(_uid: str | None) -> dict[str, list[str]]:
        # 250.0 - 50.0 = 200.0s remaining (< 244.0s required for gateway read + 4s write)
        clock["t"] = 1550.0
        return {"data:softbank-nav-monitor": [target]}

    sent_1b = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=transport_spy,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=[target]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes, side_effect=_routes_leaving_200s
        ),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
        max_duration_s=250.0,
    )
    assert sent_1b == 0
    transport_spy.assert_not_awaited()
    assert not any("RETURNING attempt_count" in q for q, _ in executed_sql)
    assert db_row["status"] == "failed"
    assert db_row["attempt_count"] == 1

    # -------------------------------------------------------------------------
    # 2. DB claim consumes remaining budget (including on 3rd attempt `attempt_count: 2 -> 3`):
    #    Transport is NOT called, row is restored to `failed` with `attempt_count = 2` (never left
    #    `uncertain` or `attempts_exhausted`), and conditional recovery never overwrites a newer `attempt_count = 3`.
    # -------------------------------------------------------------------------
    clock["t"] = 2000.0
    db_row.update(
        {
            "status": "failed",
            "attempt_count": 2,
            "error_code": "ConnectError",
        }
    )
    advance_clock_on_claim_to = 2050.0  # 200s remaining (< 244s) after claim -> release claim!
    executed_sql.clear()

    sent_2 = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=transport_spy,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=[target]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes,
            return_value={"data:softbank-nav-monitor": [target]},
        ),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
        max_duration_s=250.0,
    )
    assert sent_2 == 0
    transport_spy.assert_not_awaited()
    assert db_row["status"] == "failed"
    assert db_row["error_code"] == "ConnectError"
    assert db_row["attempt_count"] == 2

    # Sub-case 2b: Concurrent worker already advanced row to `attempt_count = 3` while this worker's
    # claim was `claimed_attempt_count = 2` -> conditional recovery (`AND attempt_count = 2`) leaves `attempt_count = 3` intact!
    clock["t"] = 3000.0
    db_row.update(
        {
            "status": "failed",
            "attempt_count": 1,
            "error_code": "ConnectError",
        }
    )
    advance_clock_on_claim_to = 3050.0
    concurrent_attempt_on_release = 3
    executed_sql.clear()

    sent_2b = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=transport_spy,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=[target]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes,
            return_value={"data:softbank-nav-monitor": [target]},
        ),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
        max_duration_s=250.0,
    )
    assert sent_2b == 0
    transport_spy.assert_not_awaited()
    assert db_row["status"] == "pending"
    assert db_row["error_code"] == "ConnectError"
    assert db_row["attempt_count"] == 3
    advance_clock_on_claim_to = None
    concurrent_attempt_on_release = None

    # -------------------------------------------------------------------------
    # 3. Real `post_data_task_gateway_notify` + synthetic `ConnectTimeout`:
    #    When 245.0s remains (>= 244.0s floor), row IS claimed and dispatched with
    #    GATEWAY_DELIVERY_READ_TIMEOUT_S (240.0s) read timeout, completes `ConnectTimeout`
    #    classification cleanly, and persists retryable `failed` (`error_code='ConnectTimeout'`).
    # -------------------------------------------------------------------------
    clock["t"] = 4000.0
    db_row.update(
        {
            "status": "failed",
            "attempt_count": 1,
            "error_code": "ConnectError",
        }
    )
    connect_record: dict[str, Any] = {
        "started": False,
        "cancelled": False,
        "timeout": None,
    }

    class _ConnectTimeoutTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(
            self, request: httpx.Request
        ) -> httpx.Response:
            connect_record["started"] = True
            connect_record["timeout"] = dict(request.extensions.get("timeout") or {})
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                connect_record["cancelled"] = True
                raise
            raise httpx.ConnectTimeout("connect timed out", request=request)

    orig_build_ephemeral_client = ct_mod._build_ephemeral_client

    def _make_connect_timeout_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=_ConnectTimeoutTransport())

    monkeypatch.setattr(
        ct_mod,
        "_build_ephemeral_client",
        create_autospec(
            orig_build_ephemeral_client,
            side_effect=_make_connect_timeout_client,
        ),
    )

    async def _routes_leaving_245s(_uid: str | None) -> dict[str, list[str]]:
        # 250.0 - 5.0 = 245.0s remaining (>= 244.0s -> claims and dispatches!)
        clock["t"] = 4005.0
        return {"data:softbank-nav-monitor": [target]}

    sent_3 = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=[target]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes, side_effect=_routes_leaving_245s
        ),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
        max_duration_s=250.0,
    )
    assert sent_3 == 0
    assert connect_record["started"] is True
    assert connect_record["cancelled"] is False
    # R12/R13: Gateway HTTP read timeout is >= GATEWAY_DELIVERY_READ_TIMEOUT_S (240s);
    # with 245.0s wall remaining minus 3.5s reserve -> 241.5s (>= 240.0s), connect stays 5.0s.
    assert connect_record["timeout"] == {
        "connect": pytest.approx(5.0),
        "read": pytest.approx(241.5),
        "write": pytest.approx(241.5),
        "pool": pytest.approx(241.5),
    }
    assert connect_record["timeout"]["read"] >= ct_mod.GATEWAY_DELIVERY_READ_TIMEOUT_S
    assert db_row["status"] == "failed"
    assert db_row["error_code"] == "ConnectTimeout"
    assert db_row["attempt_count"] == 2

    # -------------------------------------------------------------------------
    # 4. Real `post_data_task_gateway_notify` + synthetic `ReadTimeout` and explicit `unknown`:
    #    Persists `status='pending', error_code='delivery_uncertain'` and is NOT auto-resent on subsequent scan.
    # -------------------------------------------------------------------------
    clock["t"] = 5000.0
    read_timeout_calls = {"count": 0}

    class _ReadTimeoutTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(
            self, request: httpx.Request
        ) -> httpx.Response:
            read_timeout_calls["count"] += 1
            raise httpx.ReadTimeout("read timed out", request=request)

    monkeypatch.setattr(
        ct_mod,
        "_build_ephemeral_client",
        create_autospec(
            orig_build_ephemeral_client,
            side_effect=lambda: httpx.AsyncClient(
                transport=_ReadTimeoutTransport()
            ),
        ),
    )

    sent_4a = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=[target]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes,
            return_value={"data:softbank-nav-monitor": [target]},
        ),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
        max_duration_s=250.0,
    )
    assert sent_4a == 0
    assert read_timeout_calls["count"] == 1
    assert db_row["status"] == "pending"
    assert db_row["error_code"] == "delivery_uncertain"
    assert db_row["attempt_count"] == 3

    # Subsequent retry scan does NOT auto-resend uncertain row
    sent_4b = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=[target]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes,
            return_value={"data:softbank-nav-monitor": [target]},
        ),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
        max_duration_s=250.0,
    )
    assert sent_4b == 0
    assert read_timeout_calls["count"] == 1

    # Explicit gateway `unknown` response also persists `pending/delivery_uncertain`
    db_row.update(
        {
            "status": "failed",
            "attempt_count": 1,
            "error_code": "ConnectTimeout",
        }
    )

    class _UnknownResponseTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(
            self, request: httpx.Request
        ) -> httpx.Response:
            return httpx.Response(
                200,
                json={"ok": False, "status": "unknown", "code": "delivery_uncertain"},
                request=request,
            )

    monkeypatch.setattr(
        ct_mod,
        "_build_ephemeral_client",
        create_autospec(
            orig_build_ephemeral_client,
            side_effect=lambda: httpx.AsyncClient(
                transport=_UnknownResponseTransport()
            ),
        ),
    )
    sent_4c = await notify_dispatch_mod.retry_failed_notify_deliveries(
        data_task_notify_fn=ct_mod.post_data_task_gateway_notify,
        resolve_enabled_fn=create_autospec(
            resolve_dalton_notify_enabled, return_value=True
        ),
        resolve_overrides_fn=create_autospec(
            resolve_dalton_notify_overrides, return_value={}
        ),
        resolve_targets_fn=create_autospec(
            resolve_dalton_notify_targets, return_value=[target]
        ),
        resolve_routes_fn=create_autospec(
            resolve_dalton_notify_routes,
            return_value={"data:softbank-nav-monitor": [target]},
        ),
        is_admin_fn=create_autospec(_is_admin, return_value=True),
        max_duration_s=250.0,
    )
    assert sent_4c == 0
    assert db_row["status"] == "pending"
    assert db_row["error_code"] == "delivery_uncertain"
    assert db_row["attempt_count"] == 2

    # -------------------------------------------------------------------------
    # 5. `preflight.decide` reserves explicit headroom above GATEWAY_DELIVERY_READ_TIMEOUT_S (240s)
    # -------------------------------------------------------------------------
    assert preflight_mod.PREFLIGHT_RETRY_NOTIFY_MAX_DURATION_S == ct_mod.GATEWAY_DELIVERY_READ_TIMEOUT_S + 10.0
    assert preflight_mod.PREFLIGHT_RETRY_NOTIFY_TIMEOUT_S == preflight_mod.PREFLIGHT_RETRY_NOTIFY_MAX_DURATION_S + 4.0
    assert (
        preflight_mod.PREFLIGHT_RETRY_NOTIFY_TIMEOUT_S
        - preflight_mod.PREFLIGHT_RETRY_NOTIFY_MAX_DURATION_S
        >= notify_dispatch_mod.RETRY_DB_FINALIZE_RESERVE_S
    )

    observed_retry_kwargs: list[dict[str, Any]] = []

    async def _spy_retry(**kwargs: Any) -> int:
        observed_retry_kwargs.append(dict(kwargs))
        return 0

    monkeypatch.setattr(
        notify_dispatch_mod,
        "retry_failed_notify_deliveries",
        create_autospec(
            notify_dispatch_mod.retry_failed_notify_deliveries,
            side_effect=_spy_retry,
        ),
    )
    res_preflight = await preflight_mod.decide(
        {"name": "dalton-googl-watch", "user_id": ""},
        execution_id="exec-preflight-budget",
    )
    assert res_preflight is not None
    assert res_preflight.reason == "missing_user_id"
    assert observed_retry_kwargs == [
        {
            "limit": 5,
            "max_duration_s": preflight_mod.PREFLIGHT_RETRY_NOTIFY_MAX_DURATION_S,
        }
    ]


def test_feishu_card_limit_constants_match_gateway_source() -> None:
    import re
    from pathlib import Path

    from src.dalton.data_jobs.notification_payloads import (
        FEISHU_CARD_MAX_BYTES,
        FEISHU_CARD_MAX_ELEMENTS,
    )

    repo_root = Path(__file__).resolve().parents[3]
    ts_format = (
        repo_root / "integrations/dalton-channel-gateway/src/channels/feishu/format.ts"
    ).read_text(encoding="utf-8")
    m_bytes = re.search(r"export const FEISHU_CARD_MAX_BYTES\s*=\s*([0-9_]+)\s*;", ts_format)
    m_elems = re.search(r"export const FEISHU_CARD_MAX_ELEMENTS\s*=\s*([0-9_]+)\s*;", ts_format)
    assert m_bytes is not None
    assert m_elems is not None
    assert FEISHU_CARD_MAX_BYTES == int(m_bytes.group(1).replace("_", ""))
    assert FEISHU_CARD_MAX_ELEMENTS == int(m_elems.group(1).replace("_", ""))


def test_markdown_to_card_chunks_splits_oversized_sections_and_single_large_section() -> None:
    from src.dalton.data_jobs.notification_payloads import (
        FEISHU_CARD_MAX_BYTES,
        FEISHU_CARD_MAX_ELEMENTS,
        feishu_card_serialized_utf8_bytes,
        markdown_to_card_chunks,
    )

    huge_single_section = "## 超大单一章节\n\n" + "\n".join(
        f"- 第 {i} 条：高频量化数据观察及超长单一章节分片验证文本内容补充。"
        for i in range(1, 450)
    )
    assert len(huge_single_section.encode("utf-8")) > FEISHU_CARD_MAX_BYTES
    cards = markdown_to_card_chunks(huge_single_section, title="测试报告")
    assert len(cards) >= 2
    for idx, card in enumerate(cards, start=1):
        assert feishu_card_serialized_utf8_bytes(card) <= FEISHU_CARD_MAX_BYTES
        assert len(card["body"]["elements"]) <= FEISHU_CARD_MAX_ELEMENTS
        assert card["header"]["title"]["content"] == f"测试报告（{idx}/{len(cards)}）"


def test_python_gateway_and_data_copy_table_limit_constants_and_gateway_rules() -> None:
    """Locks FEISHU_CARD_TABLE_LIMIT parity and gateway __img__/table-limit/repeating-header splitting."""
    import importlib.util
    import re
    from src.dalton.data_jobs.notification_payloads import (
        FEISHU_CARD_MAX_BYTES,
        FEISHU_CARD_MAX_ELEMENTS,
        FEISHU_CARD_TABLE_LIMIT,
        count_markdown_tables,
        feishu_card_gateway_utf8_bytes,
        feishu_card_serialized_utf8_bytes,
        feishu_card_within_table_limit,
        is_feishu_card_within_envelope,
        markdown_to_card_chunks,
        split_markdown_blocks,
    )

    repo_root = Path(__file__).resolve().parents[3]
    ts_format = (
        repo_root / "integrations/dalton-channel-gateway/src/channels/feishu/format.ts"
    ).read_text(encoding="utf-8")
    m_tables = re.search(r"export const FEISHU_CARD_TABLE_LIMIT\s*=\s*([0-9_]+)\s*;", ts_format)
    assert m_tables is not None
    assert FEISHU_CARD_TABLE_LIMIT == int(m_tables.group(1).replace("_", "")) == 5

    for script_rel in (
        "scripts/dalton/data_assets/scripts/feishu_send_card.py",
        "scripts/dalton/research_runtime/scripts/feishu_send_card.py",
    ):
        spec = importlib.util.spec_from_file_location("_feishu_card_lock", repo_root / script_rel)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.FEISHU_CARD_MAX_BYTES == FEISHU_CARD_MAX_BYTES
        assert mod.FEISHU_CARD_MAX_ELEMENTS == FEISHU_CARD_MAX_ELEMENTS
        assert mod.FEISHU_CARD_TABLE_LIMIT == FEISHU_CARD_TABLE_LIMIT

    # 1. Conservative gateway __img__ expansion triggers split near 30 KB
    base_md = "## 数据摘要\n\n" + ("中概与美股量化观察正文说明细节。" * 420)
    md_with_images = base_md + "\n\n" + "\n".join(f"IMG:charts/c{i}.png" for i in range(1, 25))
    chunks_img = markdown_to_card_chunks(md_with_images, title="含图网关计量")
    assert all(feishu_card_gateway_utf8_bytes(c) <= FEISHU_CARD_MAX_BYTES for c in chunks_img)
    assert all(is_feishu_card_within_envelope(c) for c in chunks_img)

    # 2. >5 Markdown tables in a card < 30 KB still splits to satisfy FEISHU_CARD_TABLE_LIMIT
    tables_md = "\n\n".join(
        f"## 表 {i}\n\n| 标的 | 涨跌幅 |\n| --- | --- |\n| NVDA | +{i}.0% |"
        for i in range(1, 8)
    )
    assert count_markdown_tables(tables_md) == 7
    table_chunks = markdown_to_card_chunks(tables_md, title="多表格上限拆分")
    assert len(table_chunks) >= 2
    assert all(feishu_card_within_table_limit(c) for c in table_chunks)

    # 3. Long single table > 30 KB repeats header + delimiter in subsequent chunks
    hdr = "| 代码 | 名称 | 核心结论与估值变动跟踪说明 |"
    sep = "| --- | --- | --- |"
    rows = [
        f"| T{i:03d} | 标的{i} | " + ("详细说明" * 40) + " |"
        for i in range(1, 90)
    ]
    long_table_md = "## 长表拆分\n\n" + hdr + "\n" + sep + "\n" + "\n".join(rows)
    blocks = split_markdown_blocks(long_table_md, max_chars=2000)
    assert len(blocks) >= 2
    for blk in blocks:
        assert hdr in blk and sep in blk
    long_tbl_cards = markdown_to_card_chunks(long_table_md, title="长表拆卡")
    assert len(long_tbl_cards) >= 2
    for c in long_tbl_cards:
        assert feishu_card_serialized_utf8_bytes(c) <= FEISHU_CARD_MAX_BYTES
        card_contents = "\n".join(
            el["content"]
            for el in c["body"]["elements"]
            if el.get("tag") == "markdown" and isinstance(el.get("content"), str)
        )
        assert hdr in card_contents and sep in card_contents


@pytest.mark.asyncio
async def test_scheduler_first_attempt_records_card_limit_exceeded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """First-attempt scheduler delivery maps gateway not_allowed card-limit rejection to card_limit_exceeded."""
    from contextlib import asynccontextmanager
    from uuid import uuid4
    from src.dalton.data_jobs import scheduler as sched_mod

    tgt = "feishu:chat:oc_sched_card_limit"
    card_limit_res = {
        "ok": False,
        "error": "not_allowed",
        "results": [
            {
                "target": tgt,
                "ok": False,
                "error": "not_allowed",
                "message": "Feishu card size (35200 bytes) exceeds 30720 byte card limit",
            }
        ],
    }
    assert (
        sched_mod._extract_target_error_code(
            tgt, card_limit_res, "not_allowed", use_gateway_transport=True
        )
        == "card_limit_exceeded"
    )
    other_not_allowed_res = {
        "ok": False,
        "error": "not_allowed",
        "results": [
            {
                "target": tgt,
                "ok": False,
                "error": "not_allowed",
                "message": "chat is not bound to this bot",
            }
        ],
    }
    assert (
        sched_mod._extract_target_error_code(
            tgt, other_not_allowed_res, "not_allowed", use_gateway_transport=True
        )
        == "not_allowed"
    )

    run_id = str(uuid4())
    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    marked: list[dict[str, Any]] = []

    class _Cur:
        rowcount = 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def execute(self, *_a, **_kw):
            return None

    class _Conn:
        def cursor(self, **_kw):
            return _Cur()

        @asynccontextmanager
        async def transaction(self):
            yield

    async def _eval_ok(*_a, **_kw):
        return True, None, [tgt]

    async def _claim_ok(*_a, **_kw):
        return notify_dispatch_mod.ClaimAttempt(True, 1, str(uuid4()))

    async def _gateway_post(targets, *, run_id: str, gateway_url: str | None = None):  # noqa: ARG001
        return card_limit_res

    async def _mark_target(
        execution_id: str,
        channel: str,
        target: str,
        *,
        status: str,
        error_code: str | None = None,
        **_kw: Any,
    ) -> bool:
        marked.append(
            {
                "execution_id": execution_id,
                "channel": channel,
                "target": target,
                "status": status,
                "error_code": error_code,
            }
        )
        return True

    async def _fake_lock(_lock_conn):
        return None

    monkeypatch.setattr(sched_mod, "check_scheduler_lock", _fake_lock)

    outcome = await sched_mod.dispatch_data_task_run_notification(
        _Conn(),
        lock_conn=object(),
        run_id=run_id,
        job_key="us-topbottom-dm-v23",
        db_outbox_payload={
            "schema_version": 1,
            "channel": "feishu",
            "chat_id": "oc_sched_card_limit",
            "text": "hello",
            "feishu_cards": [{"card": {"schema": "2.0", "body": {"elements": []}}, "images": []}],
        },
        path_map=path_map,
        evaluate_eligibility_fn=_eval_ok,
        claim_target_fn=_claim_ok,
        post_notify_fn=_gateway_post,
        mark_target_fn=_mark_target,
    )
    assert outcome in {"pending_dispatch", "failed"}
    assert any(
        m["status"] == "failed" and m["error_code"] == "card_limit_exceeded"
        for m in marked
    ), marked


def test_blockquote_tables_counted_and_oversized_table_row_keeps_header_or_truncates() -> None:
    """Blockquoted tables count toward FEISHU_CARD_TABLE_LIMIT, >2000 char rows keep headers,
    and >single-card-limit rows truncate with （本行过长已截断） rather than headerless text."""
    from src.dalton.data_jobs.notification_payloads import (
        FEISHU_CARD_MAX_BYTES,
        count_markdown_tables,
        feishu_card_serialized_utf8_bytes,
        feishu_card_within_table_limit,
        markdown_to_card_chunks,
        split_markdown_blocks,
    )

    # 1. Blockquote tables counted just like GFM parser (6 quoted tables -> split to <= 5 per card)
    quoted_tables_md = "\n\n".join(
        f"## 引用表 {i}\n\n> | 标的 | 涨跌幅 |\n> | --- | --- |\n> | NVDA | +{i}.0% |"
        for i in range(1, 7)
    )
    assert count_markdown_tables(quoted_tables_md) == 6
    quoted_cards = markdown_to_card_chunks(quoted_tables_md, title="引用表格上限")
    assert len(quoted_cards) >= 2
    assert all(feishu_card_within_table_limit(c) for c in quoted_cards)

    # 2. Table row > 2000 chars: split_markdown_blocks never turns it into headerless plain text,
    #    and when pushed across cards, headers repeat on every card.
    hdr = "| 代码 | 说明 |"
    sep = "| --- | --- |"
    row_2500 = "| R1 | " + ("长行内容测试数据补充说明" * 210) + " |"
    assert len(row_2500) > 2000
    blocks = split_markdown_blocks(hdr + "\n" + sep + "\n" + row_2500 + "\n| R2 | tail |", max_chars=2000)
    assert len(blocks) == 2
    for blk in blocks:
        assert hdr in blk and sep in blk

    multi_long_rows_md = (
        "## 超长行多卡表\n\n"
        + hdr
        + "\n"
        + sep
        + "\n"
        + "\n".join(f"| R{i} | " + ("长行详情说明文字" * 350) + " |" for i in range(1, 15))
    )
    row_split_cards = markdown_to_card_chunks(multi_long_rows_md, title="超长行跨卡")
    assert len(row_split_cards) >= 2
    for c in row_split_cards:
        assert feishu_card_serialized_utf8_bytes(c) <= FEISHU_CARD_MAX_BYTES
        card_md = "\n".join(
            el["content"]
            for el in c["body"]["elements"]
            if el.get("tag") == "markdown" and isinstance(el.get("content"), str)
        )
        assert hdr in card_md and sep in card_md

    # 3. Single row exceeding single-card byte limit (> 30KB) -> truncated with marker & keeps header
    huge_row = "| HUGE | " + ("单行超限数据" * 2500) + " |"
    assert len(huge_row.encode("utf-8")) > FEISHU_CARD_MAX_BYTES
    huge_row_cards = markdown_to_card_chunks(
        f"## 单行超单卡上限\n\n{hdr}\n{sep}\n{huge_row}",
        title="单行截断",
    )
    assert len(huge_row_cards) == 1
    card_md = "\n".join(
        el["content"]
        for el in huge_row_cards[0]["body"]["elements"]
        if el.get("tag") == "markdown" and isinstance(el.get("content"), str)
    )
    assert feishu_card_serialized_utf8_bytes(huge_row_cards[0]) <= FEISHU_CARD_MAX_BYTES
    assert hdr in card_md and sep in card_md
    assert "（本行过长已截断）" in card_md


def test_single_section_over_30kb_fingerprint_parity() -> None:
    """A single >30KB section (prose or table) produces the same body fingerprint whether old single card or split."""
    from src.dalton.data_jobs.notification_payloads import (
        FEISHU_CARD_MAX_BYTES,
        extract_feishu_cards_body_fingerprint,
        feishu_card_serialized_utf8_bytes,
        markdown_to_card_chunks,
        markdown_to_card_elements,
        split_feishu_card_to_chunks,
    )

    # Prose single section > 30KB
    single_sec_md = "## 单章长复盘\n\n" + "\n".join(
        f"- 第 {i} 条：高频量化数据观察及超长单一章节分片验证文本内容补充。"
        for i in range(1, 500)
    )
    old_single = markdown_to_card_elements(single_sec_md, "单章测试")
    assert feishu_card_serialized_utf8_bytes(old_single) > FEISHU_CARD_MAX_BYTES
    split_cards = markdown_to_card_chunks(single_sec_md, "单章测试")
    assert len(split_cards) >= 2
    resplit = split_feishu_card_to_chunks(old_single)
    fp_old = extract_feishu_cards_body_fingerprint([old_single])
    fp_split = extract_feishu_cards_body_fingerprint(split_cards)
    fp_resplit = extract_feishu_cards_body_fingerprint(resplit)
    assert fp_old == fp_split == fp_resplit

    # Table single section > 30KB
    tbl_md = "## 单章长表格\n\n| 代码 | 详情 |\n| --- | --- |\n" + "\n".join(
        f"| T{i:03d} | 详细估值与成交额追踪数据补充说明_{i:03d} |" for i in range(1, 550)
    )
    old_tbl = markdown_to_card_elements(tbl_md, "单章表格")
    assert feishu_card_serialized_utf8_bytes(old_tbl) > FEISHU_CARD_MAX_BYTES
    split_tbl = markdown_to_card_chunks(tbl_md, "单章表格")
    assert len(split_tbl) >= 2
    assert extract_feishu_cards_body_fingerprint([old_tbl]) == extract_feishu_cards_body_fingerprint(split_tbl)


@pytest.mark.asyncio
async def test_scheduler_excludes_terminal_card_limit_failed_rows_and_preserves_error_code(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Scheduler & claim SQL exclude failed rows with terminal error_code without clearing error_code."""
    from contextlib import asynccontextmanager
    from uuid import uuid4
    from src.dalton.data_jobs import scheduler as sched_mod

    # 1. claim_target_delivery_with_attempt SQL excludes NON_RETRYABLE_TERMINAL_ERROR_CODES
    claim_sqls: list[tuple[str, Any]] = []

    class _ClaimCur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            claim_sqls.append((" ".join(sql.split()), params))

        async def fetchone(self):
            return None

    class _ClaimConn:
        def cursor(self, **_kw):
            return _ClaimCur()

    @asynccontextmanager
    async def _fake_claim_conn(_c=None):
        yield _ClaimConn()

    monkeypatch.setattr(
        notify_dispatch_mod,
        "get_db_connection",
        create_autospec(notify_dispatch_mod.get_db_connection, side_effect=_fake_claim_conn),
    )
    claimed = await notify_dispatch_mod.claim_target_delivery_with_attempt(
        "exec-term-1", "feishu", "feishu:chat:oc_term", user_id="u-1", automation_id="data:t"
    )
    assert claimed == (False, None)
    sql_text, sql_params = claim_sqls[0]
    assert "dalton_notify_deliveries.status = 'failed' AND COALESCE(dalton_notify_deliveries.error_code, '') <> ALL(%s)" in sql_text
    assert sorted(notify_dispatch_mod.NON_RETRYABLE_TERMINAL_ERROR_CODES) in sql_params

    # 2. Scheduler on existing failed card_limit_exceeded row: does NOT claim, does NOT send, settles to failed
    tgt = "feishu:chat:oc_term_sched"
    run_id = str(uuid4())
    path_map = build_path_map(host_var_dir=tmp_path / "hv", backend_var_dir=tmp_path / "bv")
    updates: list[dict[str, Any]] = []

    class _SchedCur:
        rowcount = 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def execute(self, sql: str, params: Any = None):
            updates.append({"sql": " ".join(sql.split()), "params": params})

    class _SchedConn:
        def cursor(self, **_kw):
            return _SchedCur()

        @asynccontextmanager
        async def transaction(self):
            yield

    monkeypatch.setattr(sched_mod, "check_scheduler_lock", create_autospec(sched_mod.check_scheduler_lock, return_value=None))
    claim_spy = create_autospec(notify_dispatch_mod.claim_target_delivery)
    post_spy = create_autospec(notify_dispatch_mod.post_data_task_gateway_notify)
    fetch_rows = [
        {
            "execution_id": run_id,
            "channel": "feishu",
            "target": tgt,
            "status": "failed",
            "error_code": "card_limit_exceeded",
            "attempt_count": 1,
            "payload_json": {},
        }
    ]
    outcome = await sched_mod.dispatch_data_task_run_notification(
        _SchedConn(),
        lock_conn=object(),
        run_id=run_id,
        job_key="us-topbottom-dm-v23",
        db_outbox_payload={
            "schema_version": 1,
            "channel": "feishu",
            "chat_id": "oc_term_sched",
            "text": "hello",
            "feishu_cards": [{"card": {"schema": "2.0", "body": {"elements": []}}, "images": []}],
        },
        path_map=path_map,
        evaluate_eligibility_fn=create_autospec(
            sched_mod.evaluate_user_notify_eligibility,
            return_value=(True, None, [tgt]),
        ),
        claim_target_fn=claim_spy,
        post_notify_fn=post_spy,
        fetch_deliveries_fn=create_autospec(
            notify_dispatch_mod.fetch_execution_deliveries,
            return_value=fetch_rows,
        ),
    )
    assert outcome == "failed"
    claim_spy.assert_not_awaited()
    post_spy.assert_not_awaited()
    assert updates[-1]["params"]["notify_status"] == "failed"


def test_single_column_tables_and_feishu_send_card_long_table_rows() -> None:
    """Single-column GFM tables count toward FEISHU_CARD_TABLE_LIMIT, and feishu_send_card.py
    repeats table headers and truncates oversized single rows just like backend."""
    import importlib.util
    from src.dalton.data_jobs.notification_payloads import (
        FEISHU_CARD_MAX_BYTES,
        count_markdown_tables,
        feishu_card_serialized_utf8_bytes,
        feishu_card_within_table_limit,
        is_feishu_card_within_envelope,
        markdown_to_card_chunks,
    )

    single_col_md = "\n\n".join(
        [
            "## 单列1\n\n| 标的 |\n| --- |\n| NVDA |",
            "## 单列2\n\n标的 |\n--- |\nAAPL |",
            "## 单列3\n\n| 标的\n| ---\n| MSFT",
            "## 单列4\n\n| 标的 |\n:---\n| META |",
            "## 单列5\n\n- | 标的 |\n  | --- |\n  | AMZN |",
            "## 单列6\n\n#1 |\n| --- |\n| GOOGL |",
        ]
    )
    assert count_markdown_tables(single_col_md) == 6
    backend_chunks = markdown_to_card_chunks(single_col_md, title="六张单列表格")
    assert len(backend_chunks) >= 2
    assert all(feishu_card_within_table_limit(c) for c in backend_chunks)

    repo_root = Path(__file__).resolve().parents[3]
    for script_rel in (
        "scripts/dalton/data_assets/scripts/feishu_send_card.py",
        "scripts/dalton/research_runtime/scripts/feishu_send_card.py",
    ):
        spec = importlib.util.spec_from_file_location("_feishu_send_card_tbl", repo_root / script_rel)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        assert mod.count_markdown_tables(single_col_md) == 6
        script_chunks = mod.markdown_to_card_chunks(single_col_md, title="六张单列表格")
        assert len(script_chunks) >= 2
        assert all(mod.feishu_card_within_table_limit(c) for c in script_chunks)

        hdr = "| 代码 | 说明 |"
        sep = "| --- | --- |"
        multi_long_rows = (
            "## AI 日报长表\n\n"
            + hdr
            + "\n"
            + sep
            + "\n"
            + "\n".join(f"| R{i} | " + ("AI 投研信号长行详情" * 320) + " |" for i in range(1, 14))
        )
        split_cards = mod.markdown_to_card_chunks(multi_long_rows, title="脚本长表跨卡")
        assert len(split_cards) >= 2
        for card in split_cards:
            assert mod.feishu_card_serialized_utf8_bytes(card) <= FEISHU_CARD_MAX_BYTES
            card_md = "\n".join(
                el["content"]
                for el in card["body"]["elements"]
                if el.get("tag") == "markdown" and isinstance(el.get("content"), str)
            )
            assert hdr in card_md and sep in card_md

        huge_row = "| HUGE | " + ("单行超限数据" * 2600) + " |"
        assert len(huge_row.encode("utf-8")) > FEISHU_CARD_MAX_BYTES
        trunc_cards = mod.markdown_to_card_chunks(
            f"## 脚本单行截断\n\n{hdr}\n{sep}\n{huge_row}",
            title="脚本单行截断",
        )
        assert len(trunc_cards) >= 1
        assert all(mod.feishu_card_serialized_utf8_bytes(c) <= FEISHU_CARD_MAX_BYTES for c in trunc_cards)
        assert all(mod.is_feishu_card_within_envelope(c) for c in trunc_cards)
        trunc_md = "\n".join(
            el["content"]
            for card in trunc_cards
            for el in card["body"]["elements"]
            if el.get("tag") == "markdown" and isinstance(el.get("content"), str)
        )
        assert hdr in trunc_md and sep in trunc_md
        assert "（本行过长已截断）" in trunc_md

    assert all(is_feishu_card_within_envelope(c) for c in backend_chunks)
    assert feishu_card_serialized_utf8_bytes(backend_chunks[0]) <= FEISHU_CARD_MAX_BYTES


def test_collapsible_panel_overhead_and_unsplittable_element_rejection() -> None:
    """Collapsible panel JSON overhead is included when splitting (31002-byte repro),
    and unsplittable oversized elements are rejected before returning from split_feishu_card_to_chunks."""
    import importlib.util
    from src.dalton.data_jobs.notification_payloads import (
        DataTaskNotificationError,
        FEISHU_CARD_MAX_BYTES,
        feishu_card_serialized_utf8_bytes,
        is_feishu_card_within_envelope,
        split_feishu_card_to_chunks,
    )

    def _build_panel_card(target_total_bytes: int) -> dict[str, Any]:
        # Make an inner markdown element that fits bare (< 30720 with card header),
        # but exceeds 30720 once wrapped in the collapsible_panel JSON structure.
        card = {
            "schema": "2.0",
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": {
                "title": {"tag": "plain_text", "content": "Token 用量周报"},
                "template": "indigo",
            },
            "body": {
                "direction": "vertical",
                "vertical_spacing": "10px",
                "elements": [
                    {
                        "tag": "collapsible_panel",
                        "expanded": False,
                        "header": {
                            "title": {
                                "tag": "markdown",
                                "content": "**其余长尾模型（点击展开）** <font color='grey'>汇总信息</font>",
                            },
                            "vertical_align": "center",
                            "padding": "4px 8px 4px 8px",
                            "icon": {
                                "tag": "standard_icon",
                                "token": "down-small-ccm_outlined",
                                "size": "12px 12px",
                            },
                            "icon_position": "right",
                            "icon_expanded_angle": -180,
                        },
                        "border": {"color": "grey", "corner_radius": "6px"},
                        "vertical_spacing": "6px",
                        "padding": "8px 8px 8px 8px",
                        "elements": [{"tag": "markdown", "content": ""}],
                    }
                ],
            },
        }
        # Fill with paragraph-separated lines so it hits target_total_bytes (e.g. 31002 bytes)
        line = "A" * 98 + "\n\n"
        lines: list[str] = []
        while feishu_card_serialized_utf8_bytes(card) < target_total_bytes:
            lines.append(line)
            card["body"]["elements"][0]["elements"][0]["content"] = "".join(lines).strip()
        excess = feishu_card_serialized_utf8_bytes(card) - target_total_bytes
        if excess > 0:
            cur = card["body"]["elements"][0]["elements"][0]["content"]
            card["body"]["elements"][0]["elements"][0]["content"] = cur[:-excess]
        return card

    # Exact codex repro: 31,002 bytes as panel card (> 30,720), while bare markdown fits <= 30,720
    card_31002 = _build_panel_card(31_002)
    raw_bytes = feishu_card_serialized_utf8_bytes(card_31002)
    assert raw_bytes == 31_002
    bare_probe = {
        "schema": "2.0",
        "config": card_31002["config"],
        "header": {"title": {"tag": "plain_text", "content": "Token 用量周报（999/999）"}, "template": "indigo"},
        "body": {"elements": [card_31002["body"]["elements"][0]["elements"][0]]},
    }
    assert feishu_card_serialized_utf8_bytes(bare_probe) <= FEISHU_CARD_MAX_BYTES

    split_cards = split_feishu_card_to_chunks(card_31002)
    assert len(split_cards) >= 2
    assert all(is_feishu_card_within_envelope(c) for c in split_cards)
    assert all(feishu_card_serialized_utf8_bytes(c) <= FEISHU_CARD_MAX_BYTES for c in split_cards)

    # Same fix applies to feishu_send_card.py
    repo_root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "_feishu_send_card_panel",
        repo_root / "scripts/dalton/data_assets/scripts/feishu_send_card.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    script_split = mod.split_feishu_card_to_chunks(card_31002)
    assert len(script_split) >= 2
    assert all(mod.is_feishu_card_within_envelope(c) for c in script_split)

    # Unsplittable oversized non-markdown element (e.g. >30KB div) is rejected before gateway
    unsplittable_card = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": "超限原子元素"}, "template": "indigo"},
        "body": {
            "elements": [
                {"tag": "div", "text": {"tag": "plain_text", "content": "X" * (FEISHU_CARD_MAX_BYTES + 500)}}
            ]
        },
    }
    with pytest.raises(DataTaskNotificationError) as exc_info:
        split_feishu_card_to_chunks(unsplittable_card)
    assert exc_info.value.code == "card_limit_exceeded"
    with pytest.raises(ValueError):
        mod.split_feishu_card_to_chunks(unsplittable_card)


def test_continuation_heading_fingerprint_parity_with_font_tags_and_bold_boundary_paragraphs() -> None:
    """Fingerprint stays identical across single card, split cards, and resplit card when:
    1) an oversized >30KB section has <font ...>-wrapped headings (notation or colored title);
    2) a bold-opening body paragraph falls directly on a 2000-char element boundary or after a table."""
    from src.dalton.data_jobs.notification_payloads import (
        FEISHU_CARD_MAX_BYTES,
        extract_feishu_cards_body_fingerprint,
        feishu_card_serialized_utf8_bytes,
        markdown_to_card_chunks,
        markdown_to_card_elements,
        split_feishu_card_to_chunks,
    )

    # 1a. Notation section >30KB (`## 来源` -> `<font color='grey'>**来源**</font>`)
    notation_md = "## 来源\n\n" + "\n".join(
        f"- 信源条目 {i:03d}：交易所公告、Wind 与公开披露数据交叉核对明细补充记录。"
        for i in range(1, 450)
    )
    old_notation = markdown_to_card_elements(notation_md, "市场晚报")
    assert feishu_card_serialized_utf8_bytes(old_notation) > FEISHU_CARD_MAX_BYTES
    split_notation = markdown_to_card_chunks(notation_md, "市场晚报")
    assert len(split_notation) >= 2
    resplit_notation = split_feishu_card_to_chunks(old_notation)
    assert (
        extract_feishu_cards_body_fingerprint([old_notation])
        == extract_feishu_cards_body_fingerprint(split_notation)
        == extract_feishu_cards_body_fingerprint(resplit_notation)
    )

    # 1b. Explicitly <font>-wrapped section heading >30KB
    font_heading_md = "## <font color='red'>风险提示</font>\n\n" + "\n".join(
        f"- 风险条目 {i:03d}：宏观流动性波动与汇率敞口压测补充细节观察内容。"
        for i in range(1, 450)
    )
    old_font = markdown_to_card_elements(font_heading_md, "市场晚报")
    assert feishu_card_serialized_utf8_bytes(old_font) > FEISHU_CARD_MAX_BYTES
    split_font = markdown_to_card_chunks(font_heading_md, "市场晚报")
    assert len(split_font) >= 2
    resplit_font = split_feishu_card_to_chunks(old_font)
    assert (
        extract_feishu_cards_body_fingerprint([old_font])
        == extract_feishu_cards_body_fingerprint(split_font)
        == extract_feishu_cards_body_fingerprint(resplit_font)
    )

    # 2. Bold-opening paragraph falling on a 2000-char element boundary inside >30KB single section
    para_a = "第一部分正文内容：" + ("核心标的跟踪与估值分析说明。" * 130)
    assert 1500 < len(para_a) < 1990
    bold_boundary_para = "**段首加粗重点提示**\n" + ("这是落在元素边界之后的普通段落内容。" * 40)
    tail_paras = "\n\n".join(
        f"第 {i} 段补充观察：量化跟踪成交额与隐含波动率变化细节补充说明。" * 4
        for i in range(1, 160)
    )
    bold_boundary_md = f"## 深度复盘\n\n{para_a}\n\n{bold_boundary_para}\n\n{tail_paras}"
    old_bold = markdown_to_card_elements(bold_boundary_md, "边界测试")
    assert feishu_card_serialized_utf8_bytes(old_bold) > FEISHU_CARD_MAX_BYTES
    # Verify the bold paragraph actually landed at line 0 of an interior markdown element
    assert any(
        el.get("tag") == "markdown"
        and str(el.get("content") or "").lstrip().startswith("**段首加粗重点提示**")
        for el in old_bold["body"]["elements"][1:]
    )
    split_bold = markdown_to_card_chunks(bold_boundary_md, "边界测试")
    assert len(split_bold) >= 2
    resplit_bold = split_feishu_card_to_chunks(old_bold)
    assert (
        extract_feishu_cards_body_fingerprint([old_bold])
        == extract_feishu_cards_body_fingerprint(split_bold)
        == extract_feishu_cards_body_fingerprint(resplit_bold)
    )


def test_feishu_credentials_endpoint_live_vault_rotation_and_env_saved_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/feishu-credentials resolves via resolve_feishu_app_credentials() across Vault, env, and saved sources."""
    from src.dalton.deployment_credentials import get_credential_group
    from src.dalton.deployment_credentials.snapshot import (
        build_snapshot,
        reset_active_snapshot_for_test,
        set_active_snapshot,
    )
    from src.server.services.setup_settings import environment as setup_env
    from src.server.services.setup_settings.catalog import key_specs

    pm_uid = "pm-vault-rotation-test-001"
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("DALTON_PM_USER_IDS", pm_uid)
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={pm_uid: "admin"},
        holder_user_id=pm_uid,
        patch_members_db=False,
    )
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "true")
    monkeypatch.delenv("DALTON_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("DALTON_FEISHU_APP_SECRET", raising=False)
    monkeypatch.setattr(setup_env, "_at_start", None)
    key_specs.cache_clear()
    reset_active_snapshot_for_test()

    app = FastAPI()
    app.include_router(dalton_router)
    client = TestClient(app)
    endpoint = "/api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials"
    headers = {"X-Service-Token": SERVICE_TOKEN}

    try:
        # 1. Unset in both env and saved snapshot -> 503 vault_credentials_missing
        set_active_snapshot(build_snapshot(2, {}))
        res_unset = client.post(endpoint, headers=headers, json={})
        assert res_unset.status_code == 503
        assert res_unset.headers.get("cache-control") == "no-store"
        assert res_unset.json()["code"] == "vault_credentials_missing"
        slot = get_credential_group("feishu_app")
        assert slot.source == "unset"
        assert slot.ready is False

        # 2. Saved source: complete pair returns 200; half pair returns 503 with missing list
        saved_secret = "test-secret-not-real-saved-003"
        set_active_snapshot(
            build_snapshot(
                3,
                {
                    "DALTON_FEISHU_APP_ID": "cli_saved_ok",
                    "DALTON_FEISHU_APP_SECRET": saved_secret,
                },
            )
        )
        res_saved = client.post(endpoint, headers=headers, json={})
        assert res_saved.status_code == 200
        assert res_saved.headers.get("cache-control") == "no-store"
        assert res_saved.json() == {
            "credentials": {
                "DALTON_FEISHU_APP_ID": "cli_saved_ok",
                "DALTON_FEISHU_APP_SECRET": saved_secret,
            }
        }

        set_active_snapshot(build_snapshot(4, {"DALTON_FEISHU_APP_ID": "cli_saved_half"}))
        res_saved_half = client.post(endpoint, headers=headers, json={})
        assert res_saved_half.status_code == 503
        assert res_saved_half.headers.get("cache-control") == "no-store"
        assert res_saved_half.json()["code"] == "saved_credentials_missing"
        assert res_saved_half.json()["missing"] == ["DALTON_FEISHU_APP_SECRET"]
        assert "cli_saved_half" not in res_saved_half.text

        # 3. Env source: complete pair returns 200; invalid format returns 503 with missing/invalid key
        env_secret = "test-secret-not-real-env-004"
        monkeypatch.setenv("DALTON_FEISHU_APP_ID", "cli_env_ok")
        monkeypatch.setenv("DALTON_FEISHU_APP_SECRET", env_secret)
        monkeypatch.setattr(setup_env, "_at_start", None)
        res_env = client.post(endpoint, headers=headers, json={})
        assert res_env.status_code == 200
        assert res_env.headers.get("cache-control") == "no-store"
        assert res_env.json() == {
            "credentials": {
                "DALTON_FEISHU_APP_ID": "cli_env_ok",
                "DALTON_FEISHU_APP_SECRET": env_secret,
            }
        }

        monkeypatch.setenv("DALTON_FEISHU_APP_SECRET", "bad secret with space")
        monkeypatch.setattr(setup_env, "_at_start", None)
        res_env_bad = client.post(endpoint, headers=headers, json={})
        assert res_env_bad.status_code == 503
        assert res_env_bad.headers.get("cache-control") == "no-store"
        assert res_env_bad.json()["code"] == "env_credentials_invalid"
        assert res_env_bad.json()["missing"] == ["DALTON_FEISHU_APP_SECRET"]
        assert "bad secret with space" not in res_env_bad.text
    finally:
        reset_active_snapshot_for_test()
        key_specs.cache_clear()


@pytest.mark.asyncio
async def test_feishu_credentials_endpoint_saved_rotation_and_error_code_preserved(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After d068, /feishu-credentials reads saved/env snapshot atomically and preserves 200/503 contracts."""
    import logging

    from src.dalton.deployment_credentials import get_credential_group
    from src.dalton.deployment_credentials.snapshot import (
        build_snapshot,
        reset_active_snapshot_for_test,
        set_active_snapshot,
    )
    from src.server.services.setup_settings import environment as setup_env
    from src.server.services.setup_settings.catalog import key_specs

    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "true")
    monkeypatch.delenv("DALTON_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("DALTON_FEISHU_APP_SECRET", raising=False)
    monkeypatch.setattr(setup_env, "_at_start", None)
    key_specs.cache_clear()
    reset_active_snapshot_for_test()

    app = FastAPI()
    app.include_router(dalton_router)
    endpoint = "/api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials"
    headers = {"X-Service-Token": SERVICE_TOKEN}

    old_secret = "test-secret-not-real-concurrent-old-01"
    new_secret = "test-secret-not-real-concurrent-new-02"
    invalid_secret = "test-secret-not-real bad-space-03"

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as async_client:
            # 1. Saved snapshot rotation reflects atomically on the next read.
            set_active_snapshot(
                build_snapshot(
                    1,
                    {
                        "DALTON_FEISHU_APP_ID": "cli_old_conc",
                        "DALTON_FEISHU_APP_SECRET": old_secret,
                    },
                )
            )
            res1 = await async_client.post(endpoint, headers=headers, json={})
            assert res1.status_code == 200
            assert res1.json()["credentials"]["DALTON_FEISHU_APP_SECRET"] == old_secret

            set_active_snapshot(
                build_snapshot(
                    2,
                    {
                        "DALTON_FEISHU_APP_ID": "cli_new_conc",
                        "DALTON_FEISHU_APP_SECRET": new_secret,
                    },
                )
            )
            res2 = await async_client.post(endpoint, headers=headers, json={})
            assert res2.status_code == 200
            assert res2.json()["credentials"] == {
                "DALTON_FEISHU_APP_ID": "cli_new_conc",
                "DALTON_FEISHU_APP_SECRET": new_secret,
            }
            assert get_credential_group("feishu_app").values["DALTON_FEISHU_APP_SECRET"] == new_secret

            # 2. Invalid saved format returns 503 saved_credentials_invalid without echoing secret.
            set_active_snapshot(
                build_snapshot(
                    3,
                    {
                        "DALTON_FEISHU_APP_ID": "cli_invalid_conc",
                        "DALTON_FEISHU_APP_SECRET": invalid_secret,
                    },
                )
            )
            with caplog.at_level(logging.DEBUG):
                err_res = await async_client.post(endpoint, headers=headers, json={})
            assert err_res.status_code == 503
            assert err_res.headers.get("cache-control") == "no-store"
            body = err_res.json()
            assert body["code"] == "saved_credentials_invalid"
            assert body["missing"] == ["DALTON_FEISHU_APP_SECRET"]
            assert invalid_secret not in err_res.text
            assert old_secret not in caplog.text
            assert new_secret not in caplog.text
            assert invalid_secret not in caplog.text
    finally:
        reset_active_snapshot_for_test()
        key_specs.cache_clear()


@pytest.mark.asyncio
async def test_discord_channel_lookup_reads_from_discord_bot_credential_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discord channel lookup reads DALTON_DISCORD_BOT_TOKEN via get_credential_group('discord_bot')."""
    from src.dalton.database import data_task_notifications as dtn_db
    from src.dalton.deployment_credentials.snapshot import (
        build_snapshot,
        reset_active_snapshot_for_test,
        set_active_snapshot,
    )
    from src.server.services.setup_settings import environment as setup_env

    monkeypatch.delenv("DALTON_DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})
    reset_active_snapshot_for_test()

    seen_tokens: list[str] = []

    def _fake_fetch(channel_id: str, token: str) -> dict[str, Any]:
        seen_tokens.append(token)
        return {"id": channel_id, "type": 0, "guild_id": "111222333444555666", "name": "general"}

    monkeypatch.setattr(
        dtn_db,
        "_fetch_discord_channel_sync",
        create_autospec(dtn_db._fetch_discord_channel_sync, side_effect=_fake_fetch),
    )

    try:
        # 1. Unset -> skips live lookup (returns ok=True, name=None)
        ok_none, err_none, name_none = await dtn_db.lookup_discord_guild_text_channel(
            "123456789012345678"
        )
        assert (ok_none, err_none, name_none) == (True, None, None)
        assert seen_tokens == []

        # 2. Saved snapshot token -> used for Discord channel lookup
        set_active_snapshot(
            build_snapshot(1, {"DALTON_DISCORD_BOT_TOKEN": "saved-discord-token-001"})
        )
        ok_saved, err_saved, name_saved = await dtn_db.lookup_discord_guild_text_channel(
            "123456789012345678"
        )
        assert (ok_saved, err_saved, name_saved) == (True, None, "general")
        assert seen_tokens == ["saved-discord-token-001"]

        # 3. Env token takes precedence over saved snapshot
        monkeypatch.setattr(
            setup_env, "_at_start", {"DALTON_DISCORD_BOT_TOKEN": "env-discord-token-002"}
        )
        ok_env, err_env, name_env = await dtn_db.lookup_discord_guild_text_channel(
            "123456789012345678"
        )
        assert (ok_env, err_env, name_env) == (True, None, "general")
        assert seen_tokens == ["saved-discord-token-001", "env-discord-token-002"]
    finally:
        reset_active_snapshot_for_test()


def test_outbox_contract_items_enforced_from_manifest_and_skipped_when_undeclared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outbox contract ``format: items`` enforces item count and text/media metadata for declared jobs only."""
    from src.dalton.data_jobs import manifest as manifest_mod

    base_entry = manifest_mod.load_data_task_manifest().tasks[0]
    declared_job = "custom-items-contract"
    undeclared_job = "custom-plain-items-job"
    fake_manifest = manifest_mod.DataTaskManifest(
        tasks=[
            base_entry.model_copy(
                update={
                    "task_code": "T901",
                    "job_key": declared_job,
                    "outbox_contract": manifest_mod.OutboxContractDecl(
                        format="items",
                        item_count=2,
                        items_need_text_and_media=True,
                    ),
                }
            ),
            base_entry.model_copy(
                update={
                    "task_code": "T902",
                    "job_key": undeclared_job,
                    "outbox_contract": None,
                }
            ),
        ]
    )
    monkeypatch.setattr(
        manifest_mod,
        "load_data_task_manifest",
        create_autospec(
            manifest_mod.load_data_task_manifest, return_value=fake_manifest
        ),
    )

    run_id = str(uuid4())
    run_dir = tmp_path / ".dalton-runs" / run_id
    (run_dir / "attachments").mkdir(parents=True)
    chart0 = _make_synthetic_png(b"CONTRACT-CHART-0")
    chart1 = _make_synthetic_png(b"CONTRACT-CHART-1")
    (run_dir / "attachments" / "0.png").write_bytes(chart0)
    (run_dir / "attachments" / "1.png").write_bytes(chart1)

    valid_item0 = {
        "index": 0,
        "text": "Item 0 summary",
        "media": "attachments/0.png",
        "chart_bytes": len(chart0),
        "chart_sha256": hashlib.sha256(chart0).hexdigest(),
    }
    valid_item1 = {
        "index": 1,
        "text": "Item 1 summary",
        "media": "attachments/1.png",
        "chart_bytes": len(chart1),
        "chart_sha256": hashlib.sha256(chart1).hexdigest(),
    }

    # 1. Missing one item -> DataTaskNotificationError citing job_key (not "T26")
    with pytest.raises(DataTaskNotificationError) as exc_count:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key=declared_job,
            raw_outbox={"items": [valid_item0]},
            run_artifacts_dir=run_dir,
        )
    assert declared_job in str(exc_count.value)
    assert "requires exactly 2" in str(exc_count.value)
    assert "T26" not in str(exc_count.value)

    # 2. Empty text -> DataTaskNotificationError
    with pytest.raises(DataTaskNotificationError) as exc_text:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key=declared_job,
            raw_outbox={"items": [{**valid_item0, "text": "   "}, valid_item1]},
            run_artifacts_dir=run_dir,
        )
    assert declared_job in str(exc_text.value)
    assert "T26" not in str(exc_text.value)

    # 3. Missing media -> DataTaskArtifactError
    no_media_item1 = {"index": 1, "text": "Item 1 without chart"}
    with pytest.raises(DataTaskArtifactError) as exc_media:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key=declared_job,
            raw_outbox={"items": [valid_item0, no_media_item1]},
            run_artifacts_dir=run_dir,
        )
    assert declared_job in str(exc_media.value)
    assert "T26" not in str(exc_media.value)

    # 4. Missing chart_sha256 -> DataTaskArtifactError
    no_sha_item1 = {k: v for k, v in valid_item1.items() if k != "chart_sha256"}
    with pytest.raises(DataTaskArtifactError) as exc_sha:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key=declared_job,
            raw_outbox={"items": [valid_item0, no_sha_item1]},
            run_artifacts_dir=run_dir,
        )
    assert declared_job in str(exc_sha.value)
    assert "chart_sha256" in str(exc_sha.value)
    assert "T26" not in str(exc_sha.value)

    # 5. Missing chart_bytes -> DataTaskArtifactError
    no_bytes_item1 = {k: v for k, v in valid_item1.items() if k != "chart_bytes"}
    with pytest.raises(DataTaskArtifactError) as exc_bytes:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key=declared_job,
            raw_outbox={"items": [valid_item0, no_bytes_item1]},
            run_artifacts_dir=run_dir,
        )
    assert declared_job in str(exc_bytes.value)
    assert "chart_bytes" in str(exc_bytes.value)
    assert "T26" not in str(exc_bytes.value)

    # 6. Undeclared job passes with the same single text-only items payload
    undeclared_plan = build_data_task_delivery_plan(
        run_id=run_id,
        job_key=undeclared_job,
        raw_outbox={"items": [{"index": 0, "text": "Only one text item"}]},
        run_artifacts_dir=run_dir,
    )
    assert len(undeclared_plan.items) == 1
    assert undeclared_plan.items[0].kind == "text"
    assert undeclared_plan.items[0].text == "Only one text item"


def test_outbox_contract_feishu_cards_rejects_plain_text_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tasks declaring ``outbox_contract.format == 'feishu_cards'`` reject plain-text outboxes."""
    from src.dalton.data_jobs import manifest as manifest_mod

    run_id = str(uuid4())
    run_dir = tmp_path / ".dalton-runs" / run_id
    run_dir.mkdir(parents=True)

    # Deployed manifest T27 rejects plain-text outbox
    with pytest.raises(DataTaskNotificationPrepError) as exc_t27:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key=T27_JOB_KEY,
            raw_outbox={"text": "unprepared markdown summary"},
            run_artifacts_dir=run_dir,
        )
    assert T27_JOB_KEY in str(exc_t27.value)

    # Custom manifest task declaring format=feishu_cards rejects plain text; undeclared task accepts it
    base_entry = manifest_mod.load_data_task_manifest().tasks[0]
    cards_job = "custom-feishu-cards-job"
    plain_job = "custom-unconstrained-job"
    fake_manifest = manifest_mod.DataTaskManifest(
        tasks=[
            base_entry.model_copy(
                update={
                    "task_code": "T903",
                    "job_key": cards_job,
                    "outbox_contract": manifest_mod.OutboxContractDecl(
                        format="feishu_cards"
                    ),
                }
            ),
            base_entry.model_copy(
                update={
                    "task_code": "T904",
                    "job_key": plain_job,
                    "outbox_contract": None,
                }
            ),
        ]
    )
    monkeypatch.setattr(
        manifest_mod,
        "load_data_task_manifest",
        create_autospec(
            manifest_mod.load_data_task_manifest, return_value=fake_manifest
        ),
    )

    with pytest.raises(DataTaskNotificationPrepError) as exc_custom:
        build_data_task_delivery_plan(
            run_id=run_id,
            job_key=cards_job,
            raw_outbox={"text": "plain text without feishu_cards"},
            run_artifacts_dir=run_dir,
        )
    assert cards_job in str(exc_custom.value)

    plain_plan = build_data_task_delivery_plan(
        run_id=run_id,
        job_key=plain_job,
        raw_outbox={"text": "plain text without feishu_cards"},
        run_artifacts_dir=run_dir,
    )
    assert len(plain_plan.items) == 1
    assert plain_plan.items[0].kind == "text"
    assert plain_plan.items[0].text == "plain text without feishu_cards"


def test_legacy_t26_text_only_and_card_only_outboxes_still_build_delivery_plan(
    tmp_path: Path,
) -> None:
    """Legacy T26 outboxes with only ``text`` or ``card`` still take the generic branch unchanged."""
    run_id = str(uuid4())
    run_dir = tmp_path / ".dalton-runs" / run_id
    run_dir.mkdir(parents=True)

    text_plan = build_data_task_delivery_plan(
        run_id=run_id,
        job_key=T26_JOB_KEY,
        raw_outbox={"text": "Legacy T26 plain-text digest"},
        run_artifacts_dir=run_dir,
    )
    assert len(text_plan.items) == 1
    assert text_plan.items[0].kind == "text"
    assert text_plan.items[0].text == "Legacy T26 plain-text digest"

    card_plan = build_data_task_delivery_plan(
        run_id=run_id,
        job_key=T26_JOB_KEY,
        raw_outbox={
            "card": {
                "schema": "2.0",
                "body": {
                    "elements": [{"tag": "markdown", "content": "Legacy T26 card"}]
                },
            }
        },
        run_artifacts_dir=run_dir,
    )
    assert len(card_plan.items) == 1
    assert card_plan.items[0].kind == "feishu_card"


def test_read_validated_run_artifact_unaffected_for_existing_artifacts(
    tmp_path: Path,
) -> None:
    """Reading already-persisted run artifacts via ``read_validated_run_artifact`` continues to work."""
    # Existing T26 items artifacts
    t26_run_id = str(uuid4())
    t26_run_dir = tmp_path / ".dalton-runs" / t26_run_id
    (t26_run_dir / "attachments").mkdir(parents=True)
    chart0 = _make_synthetic_png(b"EXISTING-T26-0")
    chart1 = _make_synthetic_png(b"EXISTING-T26-1")
    (t26_run_dir / "attachments" / "0.png").write_bytes(chart0)
    (t26_run_dir / "attachments" / "1.png").write_bytes(chart1)

    t26_plan = build_data_task_delivery_plan(
        run_id=t26_run_id,
        job_key=T26_JOB_KEY,
        raw_outbox={
            "items": [
                {
                    "index": 0,
                    "text": "Existing bottom",
                    "media": "attachments/0.png",
                    "chart_bytes": len(chart0),
                    "chart_sha256": hashlib.sha256(chart0).hexdigest(),
                },
                {
                    "index": 1,
                    "text": "Existing top",
                    "media": "attachments/1.png",
                    "chart_bytes": len(chart1),
                    "chart_sha256": hashlib.sha256(chart1).hexdigest(),
                },
            ]
        },
        run_artifacts_dir=t26_run_dir,
    )
    art0 = read_validated_run_artifact(
        run_id=t26_run_id,
        artifact_id="item0-media0",
        plan=t26_plan,
        run_artifacts_dir=t26_run_dir,
    )
    art1 = read_validated_run_artifact(
        run_id=t26_run_id,
        artifact_id="item1-media0",
        plan=t26_plan,
        run_artifacts_dir=t26_run_dir,
    )
    assert art0.content == chart0
    assert art0.sha256 == hashlib.sha256(chart0).hexdigest()
    assert art1.content == chart1
    assert art1.sha256 == hashlib.sha256(chart1).hexdigest()

    # Existing T27 feishu_cards snapshot artifact
    t27_run_id = str(uuid4())
    t27_run_dir = tmp_path / ".dalton-runs" / t27_run_id
    (t27_run_dir / "images").mkdir(parents=True)
    t27_chart = _make_synthetic_png(b"EXISTING-T27-CN")
    (t27_run_dir / "images" / "t27_0_cn_latest.png").write_bytes(t27_chart)

    t27_plan = build_data_task_delivery_plan(
        run_id=t27_run_id,
        job_key=T27_JOB_KEY,
        raw_outbox={
            "feishu_cards": [
                {
                    "card": {
                        "schema": "2.0",
                        "body": {
                            "elements": [
                                {"tag": "__img__", "path": "images/t27_0_cn_latest.png"}
                            ]
                        },
                    },
                    "images": [
                        {
                            "placeholder": "images/t27_0_cn_latest.png",
                            "path": "images/t27_0_cn_latest.png",
                            "filename": "cn_latest.png",
                            "size_bytes": len(t27_chart),
                            "sha256": hashlib.sha256(t27_chart).hexdigest(),
                        }
                    ],
                }
            ]
        },
        run_artifacts_dir=t27_run_dir,
    )
    t27_art = read_validated_run_artifact(
        run_id=t27_run_id,
        artifact_id="card0-img0",
        plan=t27_plan,
        run_artifacts_dir=t27_run_dir,
    )
    assert t27_art.content == t27_chart
    assert t27_art.sha256 == hashlib.sha256(t27_chart).hexdigest()


def test_t27_plugin_builder_validation_and_byte_parity(tmp_path: Path) -> None:
    """Plugin builder enforces 4-chart order, URL marker, and path traversal checks with byte-exact outbox."""
    ws_dir = tmp_path / "openclaw-data"
    _write_synthetic_t27_charts(ws_dir)
    md_text = _make_synthetic_t27_markdown()
    secret_val = "SK-SYNTHETIC-SECRET-TOKEN-999"
    md_with_secret = md_text + f"\n- 调试备注：{secret_val}"

    # Byte-exact parity with pre-refactor persist_redacted_outbox output for the fixed synthetic input
    outbox_path = ws_dir / ".dalton-runs" / "run-fixed" / "outbox.json"
    persist_redacted_outbox(
        outbox_path=outbox_path,
        redactor=SecretRedactor([secret_val]),
        job_key=T27_JOB_KEY,
        stdout_text=md_with_secret,
        workspace_dir=ws_dir,
    )
    raw_bytes = outbox_path.read_bytes()
    assert len(raw_bytes) == 4232
    assert (
        hashlib.sha256(raw_bytes).hexdigest()
        == "075a0163c22f9ba0f8bcfb078bf16654bec7482367d7fe3d6bf94ea786da25b4"
    )

    run_dir = ws_dir / ".dalton-runs" / str(uuid4())

    # Out-of-order market sections rejected through plugin builder
    swapped_md = md_text.replace("中国A股", "TMP_KR_HEADING").replace("韩国", "中国A股").replace("TMP_KR_HEADING", "韩国")
    with pytest.raises(DataTaskNotificationPrepError, match="market order"):
        adjust_batch3_payload(
            job_key=T27_JOB_KEY,
            payload={"text": swapped_md},
            stdout_text="",
            workspace_dir=ws_dir,
            run_artifacts_dir=run_dir,
        )

    # URL IMG: marker rejected
    url_md = md_text.replace(
        "IMG:/Users/everflow/.openclaw/workspace/temp/asia-leverage-crossview/charts/cn_latest.png",
        "IMG:https://evil.example/cn_latest.png",
    )
    with pytest.raises(DataTaskNotificationPrepError) as url_exc:
        adjust_batch3_payload(
            job_key=T27_JOB_KEY,
            payload={"text": url_md},
            stdout_text="",
            workspace_dir=ws_dir,
            run_artifacts_dir=run_dir,
        )
    assert url_exc.value.code == "url_rejected"

    # Absolute path outside workspace and relative '..' traversal rejected
    for bad_marker in ("IMG:/etc/cn_latest.png", "IMG:../outside/cn_latest.png"):
        escape_md = md_text.replace(
            "IMG:/Users/everflow/.openclaw/workspace/temp/asia-leverage-crossview/charts/cn_latest.png",
            bad_marker,
        )
        with pytest.raises((DataTaskNotificationPrepError, DataTaskArtifactError)) as esc_exc:
            adjust_batch3_payload(
                job_key=T27_JOB_KEY,
                payload={"text": escape_md},
                stdout_text="",
                workspace_dir=ws_dir,
                run_artifacts_dir=run_dir,
            )
        assert esc_exc.value.code == "path_traversal"


@pytest.mark.asyncio
async def test_scheduler_backend_prep_uses_message_builder_when_wrapper_left_plain_outbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend supplemental prep runs ``adjust_batch3_payload`` for any task declaring feishu_cards + message_builder."""
    from datetime import datetime, timezone

    from src.dalton.data_jobs import manifest as manifest_mod
    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        DataTaskDockerClient,
    )

    custom_job_key = "custom-asia-cards-task"
    base_entry = manifest_mod.load_data_task_manifest().by_job_key()[T27_JOB_KEY]
    custom_manifest = manifest_mod.DataTaskManifest(
        tasks=[
            base_entry.model_copy(
                update={
                    "task_code": "T927",
                    "job_key": custom_job_key,
                    "message_builder": "asia_leverage_cards",
                    "outbox_contract": manifest_mod.OutboxContractDecl(format="feishu_cards"),
                }
            )
        ]
    )
    monkeypatch.setattr(
        manifest_mod,
        "load_data_task_manifest",
        create_autospec(manifest_mod.load_data_task_manifest, return_value=custom_manifest),
    )

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    _write_synthetic_t27_charts(path_map.backend_data_root)

    run_id = str(uuid4())
    run_dir = path_map.backend_run_artifacts_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    # Wrapper wrote a plain-text outbox without rendering cards; log_tail has stale/unusable text
    # so outbox["text"] must take precedence over outcome.log_tail.
    (run_dir / "outbox.json").write_text(
        json.dumps({"text": _make_synthetic_t27_markdown()}, ensure_ascii=False),
        encoding="utf-8",
    )

    fake_outcome = ContainerInspectionOutcome(
        container_id="cid-backend-prep-ok",
        exit_code=0,
        oom_killed=False,
        running=False,
        log_tail="stale log tail without IMG markers",
    )
    finalized_calls: list[dict[str, Any]] = []

    async def _fake_finalize(conn: Any, **kwargs: Any) -> tuple[bool, int | None]:
        finalized_calls.append(kwargs)
        return True, 0

    monkeypatch.setattr(
        sched_mod,
        "start_claimed_container_run",
        create_autospec(sched_mod.start_claimed_container_run, return_value="cid-backend-prep-ok"),
    )
    monkeypatch.setattr(
        sched_mod,
        "monitor_container_until_exit",
        create_autospec(sched_mod.monitor_container_until_exit, return_value=(fake_outcome, False)),
    )
    monkeypatch.setattr(
        sched_mod,
        "finalize_task_run",
        create_autospec(sched_mod.finalize_task_run, side_effect=_fake_finalize),
    )

    slot = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    claimed_run = sched_mod.ClaimedTaskRun(
        run_id=run_id,
        job_key=custom_job_key,
        generation=1,
        runner="container",
        command_argv=["python3", "custom.py"],
        workdir="/workspace",
        timeout_seconds=60,
        no_output_timeout_seconds=60,
        required_secrets=[],
        notify_enabled=True,
        scheduled_slot_utc=slot,
        deadline_utc=slot,
    )

    await sched_mod.execute_claimed_container_run(
        object(),
        lock_conn=object(),
        docker_client=create_autospec(DataTaskDockerClient, instance=True),
        claimed=claimed_run,
        path_map=path_map,
    )

    assert len(finalized_calls) == 1
    evaluation = finalized_calls[0]["evaluation"]
    assert evaluation.ok is True
    assert evaluation.status == "succeeded"
    persisted_outbox = finalized_calls[0]["outbox_payload"]
    assert isinstance(persisted_outbox, dict)
    assert len(persisted_outbox["feishu_cards"]) == 1
    assert [img["filename"] for img in persisted_outbox["feishu_cards"][0]["images"]] == [
        "cn_latest.png",
        "kr_latest.png",
        "jp_latest.png",
        "tw_latest.png",
    ]
    assert json.loads((run_dir / "outbox.json").read_text(encoding="utf-8")) == persisted_outbox


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "builder_behavior",
    ["raise_prep_error", "return_none", "return_suppress", "return_non_card"],
)
async def test_scheduler_backend_prep_fails_run_when_builder_fails_or_returns_invalid(
    builder_behavior: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend supplemental prep fails the run with ``report_preparation_failed`` on error, None, SUPPRESS_OUTBOX, or non-card dict."""
    from datetime import datetime, timezone

    from src.dalton.data_jobs import batch3_messages as b3_mod
    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        DataTaskDockerClient,
    )

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    path_map.backend_data_root.mkdir(parents=True, exist_ok=True)

    run_id = str(uuid4())
    run_dir = path_map.backend_run_artifacts_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)

    if builder_behavior == "raise_prep_error":
        # Missing charts in backend_data_root causes the real asia_leverage_cards builder to raise.
        log_tail = _make_synthetic_t27_markdown()
    else:
        log_tail = "plain text"
        return_val: Any = {
            "return_none": None,
            "return_suppress": SUPPRESS_OUTBOX,
            "return_non_card": {"text": "still not a feishu_cards dict"},
        }[builder_behavior]
        monkeypatch.setattr(
            b3_mod,
            "adjust_batch3_payload",
            create_autospec(b3_mod.adjust_batch3_payload, return_value=return_val),
        )

    fake_outcome = ContainerInspectionOutcome(
        container_id="cid-backend-prep-fail",
        exit_code=0,
        oom_killed=False,
        running=False,
        log_tail=log_tail,
    )
    finalized_calls: list[dict[str, Any]] = []

    async def _fake_finalize(conn: Any, **kwargs: Any) -> tuple[bool, int | None]:
        finalized_calls.append(kwargs)
        return True, 0

    monkeypatch.setattr(
        sched_mod,
        "start_claimed_container_run",
        create_autospec(sched_mod.start_claimed_container_run, return_value="cid-backend-prep-fail"),
    )
    monkeypatch.setattr(
        sched_mod,
        "monitor_container_until_exit",
        create_autospec(sched_mod.monitor_container_until_exit, return_value=(fake_outcome, False)),
    )
    monkeypatch.setattr(
        sched_mod,
        "finalize_task_run",
        create_autospec(sched_mod.finalize_task_run, side_effect=_fake_finalize),
    )

    slot = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    claimed_run = sched_mod.ClaimedTaskRun(
        run_id=run_id,
        job_key=T27_JOB_KEY,
        generation=1,
        runner="container",
        command_argv=["python3", "t27.py"],
        workdir="/workspace",
        timeout_seconds=60,
        no_output_timeout_seconds=60,
        required_secrets=[],
        notify_enabled=True,
        scheduled_slot_utc=slot,
        deadline_utc=slot,
    )

    await sched_mod.execute_claimed_container_run(
        object(),
        lock_conn=object(),
        docker_client=create_autospec(DataTaskDockerClient, instance=True),
        claimed=claimed_run,
        path_map=path_map,
    )

    assert len(finalized_calls) == 1
    evaluation = finalized_calls[0]["evaluation"]
    assert evaluation.ok is False
    assert evaluation.status == "failed"
    assert str(evaluation.failure_reason or "").startswith("report_preparation_failed:")
    assert finalized_calls[0]["outbox_payload"] is None
    assert not (run_dir / "outbox.json").exists()


@pytest.mark.asyncio
async def test_scheduler_backend_prep_rejects_unresolved_img_placeholder_without_writing_outbox(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backend supplemental prep reuses delivery card validation and refuses to write cards with missing image refs."""
    from datetime import datetime, timezone

    from src.dalton.data_jobs import batch3_messages as b3_mod
    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        DataTaskDockerClient,
    )

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    path_map.backend_data_root.mkdir(parents=True, exist_ok=True)

    run_id = str(uuid4())
    run_dir = path_map.backend_run_artifacts_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)

    broken_cards_outbox = {
        "summary": "broken card",
        "feishu_cards": [
            {
                "card": {
                    "schema": "2.0",
                    "body": {
                        "elements": [
                            {"tag": "__img__", "path": "images/missing_chart.png"}
                        ]
                    },
                },
                "images": [],
            }
        ],
    }
    monkeypatch.setattr(
        b3_mod,
        "adjust_batch3_payload",
        create_autospec(b3_mod.adjust_batch3_payload, return_value=broken_cards_outbox),
    )

    fake_outcome = ContainerInspectionOutcome(
        container_id="cid-backend-prep-unresolved-img",
        exit_code=0,
        oom_killed=False,
        running=False,
        log_tail="plain text",
    )
    finalized_calls: list[dict[str, Any]] = []

    async def _fake_finalize(conn: Any, **kwargs: Any) -> tuple[bool, int | None]:
        finalized_calls.append(kwargs)
        return True, 0

    monkeypatch.setattr(
        sched_mod,
        "start_claimed_container_run",
        create_autospec(
            sched_mod.start_claimed_container_run,
            return_value="cid-backend-prep-unresolved-img",
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "monitor_container_until_exit",
        create_autospec(
            sched_mod.monitor_container_until_exit,
            return_value=(fake_outcome, False),
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "finalize_task_run",
        create_autospec(sched_mod.finalize_task_run, side_effect=_fake_finalize),
    )

    slot = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    claimed_run = sched_mod.ClaimedTaskRun(
        run_id=run_id,
        job_key=T27_JOB_KEY,
        generation=1,
        runner="container",
        command_argv=["python3", "t27.py"],
        workdir="/workspace",
        timeout_seconds=60,
        no_output_timeout_seconds=60,
        required_secrets=[],
        notify_enabled=True,
        scheduled_slot_utc=slot,
        deadline_utc=slot,
    )

    await sched_mod.execute_claimed_container_run(
        object(),
        lock_conn=object(),
        docker_client=create_autospec(DataTaskDockerClient, instance=True),
        claimed=claimed_run,
        path_map=path_map,
    )

    assert len(finalized_calls) == 1
    evaluation = finalized_calls[0]["evaluation"]
    assert evaluation.ok is False
    assert evaluation.status == "failed"
    assert str(evaluation.failure_reason or "").startswith("report_preparation_failed:")
    assert evaluation.details.get("report_prep_code") == "unresolved_placeholder"
    assert finalized_calls[0]["outbox_payload"] is None
    assert not (run_dir / "outbox.json").exists()


@pytest.mark.asyncio
async def test_scheduler_backend_prep_fills_missing_image_metadata_before_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A builder card whose staged image omits size_bytes/sha256 gets them filled before the shared validation runs."""
    from datetime import datetime, timezone

    from src.dalton.data_jobs import batch3_messages as b3_mod
    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        DataTaskDockerClient,
    )

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    path_map.backend_data_root.mkdir(parents=True, exist_ok=True)

    run_id = str(uuid4())
    run_dir = path_map.backend_run_artifacts_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)

    (run_dir / "images").mkdir(parents=True, exist_ok=True)
    (run_dir / "images" / "chart.png").write_bytes(
        _make_valid_png_bytes(width=18, height=18, rgb=(20, 90, 180))
    )
    broken_cards_outbox = {
        "summary": "card without image metadata",
        "feishu_cards": [
            {
                "card": {
                    "schema": "2.0",
                    "body": {
                        "elements": [
                            {"tag": "__img__", "path": "images/chart.png"}
                        ]
                    },
                },
                "images": [{"placeholder": "images/chart.png", "path": "images/chart.png"}],
            }
        ],
    }
    monkeypatch.setattr(
        b3_mod,
        "adjust_batch3_payload",
        create_autospec(b3_mod.adjust_batch3_payload, return_value=broken_cards_outbox),
    )

    fake_outcome = ContainerInspectionOutcome(
        container_id="cid-backend-prep-fill-metadata",
        exit_code=0,
        oom_killed=False,
        running=False,
        log_tail="plain text",
    )
    finalized_calls: list[dict[str, Any]] = []

    async def _fake_finalize(conn: Any, **kwargs: Any) -> tuple[bool, int | None]:
        finalized_calls.append(kwargs)
        return True, 0

    monkeypatch.setattr(
        sched_mod,
        "start_claimed_container_run",
        create_autospec(
            sched_mod.start_claimed_container_run,
            return_value="cid-backend-prep-fill-metadata",
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "monitor_container_until_exit",
        create_autospec(
            sched_mod.monitor_container_until_exit,
            return_value=(fake_outcome, False),
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "finalize_task_run",
        create_autospec(sched_mod.finalize_task_run, side_effect=_fake_finalize),
    )

    slot = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    claimed_run = sched_mod.ClaimedTaskRun(
        run_id=run_id,
        job_key=T27_JOB_KEY,
        generation=1,
        runner="container",
        command_argv=["python3", "t27.py"],
        workdir="/workspace",
        timeout_seconds=60,
        no_output_timeout_seconds=60,
        required_secrets=[],
        notify_enabled=True,
        scheduled_slot_utc=slot,
        deadline_utc=slot,
    )

    await sched_mod.execute_claimed_container_run(
        object(),
        lock_conn=object(),
        docker_client=create_autospec(DataTaskDockerClient, instance=True),
        claimed=claimed_run,
        path_map=path_map,
    )

    assert len(finalized_calls) == 1
    evaluation = finalized_calls[0]["evaluation"]
    assert evaluation.ok is True, evaluation.failure_reason
    written = json.loads((run_dir / "outbox.json").read_text(encoding="utf-8"))
    image = written["feishu_cards"][0]["images"][0]
    assert image["size_bytes"] > 0
    assert len(image["sha256"]) == 64


@pytest.mark.asyncio
async def test_scheduler_bad_manifest_does_not_block_unrelated_run_finalization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the manifest fails to load, an unrelated succeeded run logs a warning and finalizes normally."""
    from datetime import datetime, timezone

    from src.dalton.data_jobs import manifest as manifest_mod
    from src.dalton.data_jobs import scheduler as sched_mod
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        DataTaskDockerClient,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    run_id = str(uuid4())
    run_dir = path_map.backend_run_artifacts_dir(run_id)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "outbox.json").write_text(
        json.dumps({"text": "unrelated plain text"}, ensure_ascii=False),
        encoding="utf-8",
    )

    bad_manifest = tmp_path / "bad_manifest.yaml"
    bad_manifest.write_text("tasks: [unclosed\n", encoding="utf-8")
    monkeypatch.setattr(manifest_mod, "DEPLOYMENT_MANIFEST_PATH", bad_manifest)
    manifest_mod.load_data_task_manifest.cache_clear()

    fake_outcome = ContainerInspectionOutcome(
        container_id="cid-bad-manifest-ok",
        exit_code=0,
        oom_killed=False,
        running=False,
        log_tail="ok",
    )
    finalized_calls: list[dict[str, Any]] = []

    async def _fake_finalize(conn: Any, **kwargs: Any) -> tuple[bool, int | None]:
        finalized_calls.append(kwargs)
        return True, 0

    monkeypatch.setattr(
        sched_mod,
        "start_claimed_container_run",
        create_autospec(
            sched_mod.start_claimed_container_run, return_value="cid-bad-manifest-ok"
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "monitor_container_until_exit",
        create_autospec(
            sched_mod.monitor_container_until_exit, return_value=(fake_outcome, False)
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "evaluate_task_run",
        create_autospec(
            sched_mod.evaluate_task_run,
            return_value=TaskEvaluationResult(ok=True, status="succeeded"),
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "finalize_task_run",
        create_autospec(sched_mod.finalize_task_run, side_effect=_fake_finalize),
    )

    slot = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
    claimed_run = sched_mod.ClaimedTaskRun(
        run_id=run_id,
        job_key="quantum-ew-monitor",
        generation=1,
        runner="container",
        command_argv=["python3", "t32.py"],
        workdir="/workspace",
        timeout_seconds=60,
        no_output_timeout_seconds=60,
        required_secrets=[],
        notify_enabled=True,
        scheduled_slot_utc=slot,
        deadline_utc=slot,
    )

    try:
        with caplog.at_level("WARNING"):
            await sched_mod.execute_claimed_container_run(
                object(),
                lock_conn=object(),
                docker_client=create_autospec(DataTaskDockerClient, instance=True),
                claimed=claimed_run,
                path_map=path_map,
            )
    finally:
        manifest_mod.load_data_task_manifest.cache_clear()

    assert len(finalized_calls) == 1
    evaluation = finalized_calls[0]["evaluation"]
    assert evaluation.ok is True
    assert evaluation.status == "succeeded"
    assert finalized_calls[0]["outbox_payload"] == {"text": "unrelated plain text"}
    assert any("Failed to load data-task manifest" in r.message for r in caplog.records)
