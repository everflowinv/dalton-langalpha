"""Unit tests for dalton-wechat-mp store, batched sync, backfill, alerts, and image enqueueing."""

from __future__ import annotations

import http.client
import importlib.util
import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins" / "dalton-wechat-mp"
CODE_ROOT = REPO_ROOT / "scripts" / "dalton" / "research_runtime"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


store_mod = _load_module("test_wechat_mp_store_mod", PLUGIN_DIR / "store.py")
sync_mod = _load_module("test_wechat_mp_sync_mod", PLUGIN_DIR / "sync.py")


def _fake_embed(texts: list[str]) -> list[list[float]]:
    out: list[list[float]] = []
    for idx, _txt in enumerate(texts):
        vec = [0.0] * store_mod.DIMS
        vec[idx % store_mod.DIMS] = 1.0
        out.append(vec)
    return out


def _write_accounts(path: Path, accounts: list[dict[str, Any]], **extra: Any) -> Path:
    payload = {
        "schema_version": 1,
        "lookback_days": 14,
        "max_daily_reads_per_account": 10,
        "max_daily_reads_total": 40,
        "backfill_months": 6,
        "backfill_max_reads_per_run": 100,
        "accounts": accounts,
        **extra,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _enable_real_wechat_mp_plugin(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(CODE_ROOT / "extra_plugins"))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(CODE_ROOT))
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(root))
    monkeypatch.setenv("APP_ENV", "everflow")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", raising=False)


def test_template_accounts_preset_and_bootstrap_copy(tmp_path: Path) -> None:
    template = json.loads((PLUGIN_DIR / "config" / "accounts.json").read_text(encoding="utf-8"))
    accounts = template["accounts"]
    assert len(accounts) == 19
    known = {a["name"]: a["institution_id"] for a in accounts if a["institution_id"]}
    unresolved = [a["name"] for a in accounts if a["institution_id"] is None]
    assert len(known) == 17
    assert known["180K"] == "INST_7DE35A1B"
    assert known["本分阿卓"] == "INST_SOCIAL_E125F9FA"
    assert known["午夜巴黎 v"] == "INST_SOCIAL_C3B9A8B9"
    assert unresolved == ["范德依彪", "中环菠萝包"]

    runtime_cfg = tmp_path / "host-cfg" / "wechat-mp-accounts.json"
    assert not runtime_cfg.exists()
    loaded_path, loaded_cfg = sync_mod.load_accounts_config(runtime_cfg)
    assert loaded_path == runtime_cfg.resolve()
    assert runtime_cfg.is_file()
    assert len(loaded_cfg["accounts"]) == 19


def test_batched_pagination_attribution_and_multipage_get_document(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [
            {"name": "本分阿卓", "institution_id": "INST_A", "enabled": True},
            {"name": "180K", "institution_id": "INST_B", "enabled": True},
        ],
    )

    search_calls: list[dict[str, Any]] = []
    doc_calls: list[dict[str, Any]] = []

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            search_calls.append(dict(args))
            cursor = args.get("cursor")
            if cursor is None:
                return {
                    "results": [
                        {
                            "doc_id": "doc_new_a",
                            "title": "芯片周期观察",
                            "publish_time": "2026-12-02 09:00:00",
                            "institution_id": ["INST_A"],
                            "institution_name": ["本分阿卓"],
                        },
                        {
                            "doc_id": "doc_stray",
                            "title": "无关来源",
                            "publish_time": "2026-12-02 08:00:00",
                            "institution_id": ["INST_OTHER"],
                            "institution_name": ["其他号"],
                        },
                    ],
                    "has_more": True,
                    "cursor": "page_2",
                }
            if cursor == "page_2":
                return {
                    "results": [
                        {
                            "doc_id": "doc_old_b",
                            "title": "算力拆解",
                            "publish_time": "2026-12-01 18:00:00",
                            "institution_id": "INST_B",
                            "institution_name": "180K",
                        },
                        {
                            # Older than 14-day window (today=2026-12-02 -> 2026-11-18) -> skipped
                            "doc_id": "doc_too_old",
                            "title": "太旧文章",
                            "publish_time": "2026-11-10 10:00:00",
                            "institution_id": ["INST_A"],
                            "institution_name": ["本分阿卓"],
                        },
                    ],
                    "has_more": False,
                    "cursor": None,
                }
            raise AssertionError(f"unexpected cursor: {cursor}")
        if name == "get_document":
            doc_calls.append(dict(args))
            if args["doc_id"] == "doc_old_b":
                if args["offset"] == 0:
                    return {
                        "text": "第一段长文。" * 400,
                        "content_sha256": "sha_b",
                        "next_offset": 2400,
                        "complete": False,
                        "metadata": {"source_url": "https://example.test/b"},
                    }
                return {
                    "text": "第二段收尾。" * 100,
                    "content_sha256": "sha_b",
                    "next_offset": None,
                    "complete": False,  # mirrors server.mjs on page 2
                    "metadata": {"source_url": "https://example.test/b"},
                }
            return {
                "text": "本分阿卓纯文本正文内容。",
                "content_sha256": "sha_a",
                "next_offset": None,
                "complete": True,
                "metadata": {},
            }
        raise AssertionError(f"unexpected tool: {name}")

    res = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: True,
    )
    assert res["ok"] is True
    assert res["pages_fetched"] == 2
    assert len(search_calls) == 2
    assert search_calls[0]["document_categories"] == ["news"]
    assert set(search_calls[0]["source_ids"]) == {"INST_A", "INST_B"}
    assert search_calls[0]["sort"] == "newest"
    assert search_calls[0]["limit"] == 50

    # Stray account and out-of-window article excluded
    assert res["found"] == 2
    assert res["captured_new"] == 2
    assert res["reads_used"] == 2
    # doc_old_b read in 2 pages via next_offset
    b_calls = [c for c in doc_calls if c["doc_id"] == "doc_old_b"]
    assert [c["offset"] for c in b_calls] == [0, 2400]

    # Originals saved and DB rows attributed properly
    assert (store.originals_dir / "doc_old_b.json").is_file()
    assert (store.originals_dir / "doc_new_a.json").is_file()
    with store.connect() as conn:
        rows = {
            r["ae_doc_id"]: dict(r)
            for r in conn.execute("SELECT ae_doc_id, institution_id, account_name, status, body FROM documents").fetchall()
        }
    assert set(rows.keys()) == {"doc_new_a", "doc_old_b"}
    assert rows["doc_new_a"]["account_name"] == "本分阿卓"
    assert rows["doc_old_b"]["account_name"] == "180K"
    assert rows["doc_old_b"]["status"] == "indexed"
    assert "第一段长文。" in rows["doc_old_b"]["body"] and "第二段收尾。" in rows["doc_old_b"]["body"]


def test_account_id_resolution_unique_vs_ambiguous_and_not_found(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [
            {"name": "午夜巴黎 v", "institution_id": None, "enabled": True},
            {"name": "同名歧义号", "institution_id": None, "enabled": True},
            {"name": "范德依彪", "institution_id": None, "enabled": True},
        ],
    )
    alerts_sent: list[dict[str, Any]] = []

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library" and "query" in args:
            q = args["query"]
            if q == "午夜巴黎 v":
                return {
                    "results": [
                        {"doc_id": "x1", "institution_id": ["INST_PARIS"], "institution_name": ["午夜巴黎V"]},
                        {"doc_id": "x2", "institution_id": ["INST_OTHER"], "institution_name": ["巴黎财经"]},
                    ]
                }
            if q == "同名歧义号":
                return {
                    "results": [
                        {"doc_id": "y1", "institution_id": ["INST_DUP_1"], "institution_name": ["同名歧义号"]},
                        {"doc_id": "y2", "institution_id": ["INST_DUP_2"], "institution_name": ["同名 歧义号"]},
                    ]
                }
            return {
                "results": [
                    {"doc_id": "z1", "institution_id": ["INST_CAND"], "institution_name": ["范德候选"]},
                ]
            }
        if name == "search_library":
            assert args["source_ids"] == ["INST_PARIS"]
            return {"results": [], "has_more": False, "cursor": None}
        raise AssertionError(f"unexpected call: {name} {args}")

    res = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts_sent.append(p), True)[1],
    )
    assert res["resolution"]["resolved"] == [
        {"name": "午夜巴黎 v", "institution_id": "INST_PARIS", "institution_name": "午夜巴黎V"}
    ]
    unresolved_map = {u["name"]: u for u in res["resolution"]["unresolved"]}
    assert unresolved_map["同名歧义号"]["reason"] == "ambiguous"
    assert len(unresolved_map["同名歧义号"]["candidates"]) == 2
    assert unresolved_map["范德依彪"]["reason"] == "not_found"
    assert unresolved_map["范德依彪"]["candidates"][0]["institution_id"] == "INST_CAND"

    # Unique match written back; ambiguous & not_found remain null
    persisted = json.loads(acc_file.read_text(encoding="utf-8"))
    by_name = {a["name"]: a["institution_id"] for a in persisted["accounts"]}
    assert by_name["午夜巴黎 v"] == "INST_PARIS"
    assert by_name["同名歧义号"] is None
    assert by_name["范德依彪"] is None

    # Ops alert sent once for unresolved accounts, deduplicated on second run same day
    assert len(alerts_sent) == 1
    assert "同名歧义号" in alerts_sent[0]["detail"]
    assert "范德依彪" in alerts_sent[0]["detail"]

    sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts_sent.append(p), True)[1],
    )
    assert len(alerts_sent) == 1  # deduped same day


def test_two_level_dedup_and_image_enqueue(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [
            {"name": "本分阿卓", "institution_id": "INST_A", "enabled": True},
            {"name": "培风客", "institution_id": "INST_B", "enabled": True},
        ],
    )
    doc_fetches: list[str] = []
    shared_body = "完全相同的长文内容，被两个公众号互相转载。" * 20

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {
                        "doc_id": "ae_101",
                        "title": "首发文章",
                        "publish_time": "2026-12-01 10:00:00",
                        "institution_id": ["INST_A"],
                    },
                    {
                        "doc_id": "ae_202",
                        "title": "转载文章",
                        "publish_time": "2026-12-02 10:00:00",
                        "institution_id": ["INST_B"],
                    },
                ],
                "has_more": False,
                "cursor": None,
            }
        if name == "get_document":
            doc_fetches.append(args["doc_id"])
            return {"text": shared_body, "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    res1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert res1["captured_new"] == 1
    assert res1["body_deduped"] == 1
    assert doc_fetches == ["ae_101", "ae_202"]

    # Check only 1 document row exists, with both alphaengine: aliases and body: alias
    with store.connect() as conn:
        docs = conn.execute("SELECT id, ae_doc_id FROM documents").fetchall()
        aliases = {r["alias_key"]: r["doc_id"] for r in conn.execute("SELECT alias_key, doc_id FROM aliases").fetchall()}
    assert len(docs) == 1
    doc_int_id = docs[0]["id"]
    assert aliases["alphaengine:ae_101"] == doc_int_id
    assert aliases["alphaengine:ae_202"] == doc_int_id
    assert aliases[f"body:{store_mod.sha256_text(shared_body)}"] == doc_int_id

    # Verify image queue job written with source="wechat-mp" and kind="tmtb" ONLY for the new doc
    queue_files = sorted((tmp_path / "state" / "research-images" / "queue").glob("*.json"))
    assert len(queue_files) == 1
    job = json.loads(queue_files[0].read_text(encoding="utf-8"))
    assert job["source"] == "wechat-mp"
    assert job["doc_key"] == "alphaengine:ae_101"
    assert job["kind"] == "tmtb"
    assert job["payload"] == {"doc_id": "ae_101"}
    assert job["metadata"]["parent_document_id"] == "wxmp:ae_101"
    assert job["metadata"]["original_source"] == "本分阿卓"

    # Second sync: both ae_101 and ae_202 skipped before get_document (0 reads)
    doc_fetches.clear()
    res2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert res2["reads_used"] == 0
    assert res2["already_known"] == 2
    assert doc_fetches == []


def test_daily_caps_per_account_and_total_and_next_day_catchup(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    # 5 accounts, each with 12 unread articles (60 total) -> per-account cap 10, total cap 40
    accounts = [
        {"name": f"Acc{i}", "institution_id": f"INST_{i}", "enabled": True}
        for i in range(5)
    ]
    acc_file = _write_accounts(tmp_path / "accounts.json", accounts)

    all_items: list[dict[str, Any]] = []
    for i in range(5):
        for j in range(12):
            day = f"2026-11-{20 + j:02d}" if j < 11 else "2026-12-01"
            all_items.append(
                {
                    "doc_id": f"doc_{i}_{j:02d}",
                    "title": f"Title {i}-{j}",
                    "publish_time": f"{day} 09:00:00",
                    "institution_id": [f"INST_{i}"],
                }
            )
    # Newest first as returned by AlphaEngine
    all_items.sort(key=lambda x: (x["publish_time"], x["doc_id"]), reverse=True)
    seen_windows: list[tuple[str, str]] = []

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            d_from = args["date_from"]
            d_to = args["date_to"]
            if args.get("cursor") is None:
                seen_windows.append((d_from, d_to))
            filtered = [it for it in all_items if d_from <= it["publish_time"][:10] <= d_to]
            offset = int(args.get("cursor") or 0)
            page = filtered[offset : offset + args["limit"]]
            has_more = offset + len(page) < len(filtered)
            return {"results": page, "has_more": has_more, "cursor": offset + len(page) if has_more else None}
        if name == "get_document":
            return {"text": f"Unique body for {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    # Day 1 (2026-12-02): fixed 14-day window [2026-11-18, 2026-12-02], capped at 40 total, max 10 per account
    res1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert res1["reads_used"] == 40
    assert res1["deferred_count"] == 20
    assert all(cnt <= 10 for cnt in res1["reads_by_account"].values())
    assert seen_windows[0] == ("2026-11-18", "2026-12-02")
    # Coverage-date state machine removed: sync_state has no last_covered_date or query_start_date
    states = store.get_sync_states()
    for st in states.values():
        assert "last_covered_date" not in st
        assert "query_start_date" not in st

    # Day 2 (2026-12-03): fixed 14-day window [2026-11-19, 2026-12-03], skips 40 known & reads remaining 20
    res2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-03",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert seen_windows[1] == ("2026-11-19", "2026-12-03")
    assert res2["already_known"] == 40
    assert res2["reads_used"] == 20
    assert res2["deferred_count"] == 0
    assert store.status()["documents"] == 60


def test_backfill_6_month_clamp_100_cap_resumable_and_auto_stop(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )

    # 135 articles across 2026-06-05 .. 2026-11-30 plus 5 older articles outside 6-month window (2026-03-01)
    catalog: list[dict[str, Any]] = []
    base = sync_mod.datetime.strptime("2026-11-30", "%Y-%m-%d")
    for idx in range(135):
        day = (base - sync_mod.timedelta(days=idx)).strftime("%Y-%m-%d")
        catalog.append(
            {
                "doc_id": f"bf_{idx:03d}",
                "title": f"Backfill {idx}",
                "publish_time": f"{day} 10:00:00",
                "institution_id": ["INST_A"],
            }
        )
    for idx in range(5):
        catalog.append(
            {
                "doc_id": f"too_old_{idx}",
                "title": f"Old {idx}",
                "publish_time": f"2026-03-0{idx + 1} 10:00:00",
                "institution_id": ["INST_A"],
            }
        )

    mcp_calls: list[str] = []

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        mcp_calls.append(name)
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            d_from, d_to = args["date_from"], args["date_to"]
            filtered = [it for it in catalog if d_from <= it["publish_time"][:10] <= d_to]
            offset = int(args.get("cursor") or 0)
            page = filtered[offset : offset + args["limit"]]
            has_more = offset + len(page) < len(filtered)
            return {"results": page, "has_more": has_more, "cursor": offset + len(page) if has_more else None}
        if name == "get_document":
            return {"text": f"Backfill body {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    # Request --since 2025-01-01 -> clamped to 6 months before 2026-12-02 = 2026-06-02
    r1 = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        since="2025-01-01",
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert r1["since"] == "2026-06-02"
    assert r1["status"] == "in_progress"
    assert r1["reads_used"] == 100
    assert r1["captured_new"] == 100

    # Run 2 resumes from checkpoint, reads remaining 35 and marks completed
    r2 = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        since="2025-01-01",
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert r2["status"] == "completed"
    assert r2["reads_used"] == 35
    assert r2["captured_new"] == 35
    assert store.status()["documents"] == 135

    # Run 3 auto-stops immediately with 0 MCP calls
    mcp_calls.clear()
    r3 = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        since="2025-01-01",
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert r3["status"] == "already_completed"
    assert r3["reads_used"] == 0
    assert mcp_calls == []


def test_embedding_failure_preserves_pending_and_retries_without_reread(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "思想钢印", "institution_id": "INST_G", "enabled": True}],
    )
    long_body = ("价值投资与市场周期深度分析段落。" * 90 + "\n\n") * 3
    get_doc_calls = 0

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        nonlocal get_doc_calls
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {
                        "doc_id": "ae_embed_fail",
                        "title": "长文测试",
                        "publish_time": "2026-12-02 08:00:00",
                        "institution_id": ["INST_G"],
                    }
                ],
                "has_more": False,
                "cursor": None,
            }
        if name == "get_document":
            get_doc_calls += 1
            return {"text": long_body, "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    def failing_embed(_texts: list[str]) -> list[list[float]]:
        raise RuntimeError("gemini_503")

    res1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=failing_embed,
    )
    assert res1["ok"] is False
    assert res1["captured_new"] == 1
    assert res1["embedding"]["ok"] is False
    assert get_doc_calls == 1
    st1 = store.status()
    assert st1["documents"] == 1
    assert st1["pending_documents"] == 1
    assert st1["indexed_documents"] == 0
    assert st1["chunks"] == 0

    # Next run: get_document is NOT called again, pending doc gets chunked & embedded
    res2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert res2["ok"] is True
    assert get_doc_calls == 1
    st2 = store.status()
    assert st2["indexed_documents"] == 1
    assert st2["pending_documents"] == 0
    assert st2["chunks"] >= 2

    with store.connect() as conn:
        chunk_rows = conn.execute("SELECT content, embedding FROM chunks ORDER BY chunk_index").fetchall()
    for ch in chunk_rows:
        assert len(ch["content"]) <= store_mod.MAX_CHUNK_CHARS
        vec = np.frombuffer(ch["embedding"], dtype=np.float32)
        assert vec.shape == (store_mod.DIMS,)


def test_ops_alerts_three_conditions_and_quota_silence(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "zartbot", "institution_id": "INST_Z", "enabled": True}],
    )
    alerts: list[dict[str, Any]] = []

    # 1. Quota hit -> NO ops alert, consecutive_failures stays 0
    def quota_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {
                        "doc_id": "ae_q1",
                        "title": "Quota Test",
                        "publish_time": "2026-12-02 09:00:00",
                        "institution_id": ["INST_Z"],
                    }
                ],
                "has_more": False,
                "cursor": None,
            }
        raise sync_mod.AlphaEngineError("无查看权限或额度已达上限")

    rq = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=quota_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
    )
    assert rq["quota_hit"] is True
    assert alerts == []
    assert store.get_sync_states()["INST_Z"]["consecutive_failures"] == 0

    # 2. Auth失效 -> sends alphaengine_login_required (no detail), deduplicated same day
    def bad_auth_mcp(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "token_expired"}
        raise AssertionError(name)

    ra = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=bad_auth_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
    )
    assert ra["status"] == "alphaengine_unavailable"
    assert alerts == [{"code": "alphaengine_login_required"}]

    # 3. Account failing 2 consecutive days -> alerts on day 2 only
    def failing_doc_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {
                        "doc_id": "ae_err",
                        "title": "Err Doc",
                        "publish_time": "2026-12-03 09:00:00",
                        "institution_id": ["INST_Z"],
                    }
                ],
                "has_more": False,
                "cursor": None,
            }
        raise sync_mod.AlphaEngineError("E_INTERNAL: upstream parse error")

    alerts.clear()
    sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-03",
        mcp_fn=failing_doc_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
    )
    assert store.get_sync_states()["INST_Z"]["consecutive_failures"] == 1
    assert alerts == []  # 1st day failure does not alert

    sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-04",
        mcp_fn=failing_doc_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
    )
    assert store.get_sync_states()["INST_Z"]["consecutive_failures"] == 2
    assert len(alerts) == 1
    assert "zartbot" in alerts[0]["detail"]


def test_shared_sync_lock_and_integrity_error_handled_as_existing(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )

    def should_not_call_mcp(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError(f"MCP should not be called while lock is held: {name}")

    # Holding shared lock blocks both run_sync and run_backfill cleanly
    with store.acquire_sync_lock(blocking=False) as locked:
        assert locked is True
        rs = sync_mod.run_sync(
            store=store,
            accounts_path=acc_file,
            today="2026-12-02",
            mcp_fn=should_not_call_mcp,
            embed_fn=_fake_embed,
        )
        rb = sync_mod.run_backfill(
            store=store,
            accounts_path=acc_file,
            today="2026-12-02",
            mcp_fn=should_not_call_mcp,
            embed_fn=_fake_embed,
        )
    assert rs["ok"] is True and rs["status"] == "locked"
    assert rb["ok"] is True and rb["status"] == "locked"

    # Unique constraint collision on documents.ae_doc_id (even if alias row was missing) is treated as reused
    first = store.capture(
        ae_doc_id="ae_collide",
        institution_id="INST_A",
        account_name="本分阿卓",
        title="冲突测试",
        body="正文内容一",
        publish_date="2026-12-02",
        enqueue_images=False,
    )
    assert first["reused"] is False
    with store.connect(write=True) as conn, conn:
        conn.execute("DELETE FROM aliases")
    second = store.capture(
        ae_doc_id="ae_collide",
        institution_id="INST_A",
        account_name="本分阿卓",
        title="冲突测试",
        body="正文内容二",
        publish_date="2026-12-02",
        enqueue_images=False,
    )
    assert second["ok"] is True
    assert second["reused"] is True
    assert second["dedup_reason"] == "alphaengine_id"
    assert second["doc_id_int"] == first["doc_id_int"]


def test_14_day_window_cursor_pagination_and_next_day_resume(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [
            {"name": "AccA", "institution_id": "INST_A", "enabled": True},
            {"name": "AccB", "institution_id": "INST_B", "enabled": True},
        ],
    )

    # 1. Empty page or out-of-window item with has_more=True keeps paging until has_more=False (or max_pages)
    calls: list[Any] = []

    def paged_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            calls.append(args.get("cursor"))
            if args.get("cursor") is None:
                return {
                    "results": [
                        {
                            "doc_id": "out_of_window",
                            "title": "Out Of Window",
                            "publish_time": "2026-10-01 09:00:00",
                            "institution_id": ["INST_A"],
                        }
                    ],
                    "has_more": True,
                    "cursor": "p2",
                }
            if args.get("cursor") == "p2":
                return {
                    "results": [
                        {
                            "doc_id": "doc_p2",
                            "title": "Page 2",
                            "publish_time": "2026-12-02 09:00:00",
                            "institution_id": ["INST_A"],
                        }
                    ],
                    "has_more": True,
                    "cursor": "p3",
                }
            raise AssertionError("should stop at max_pages=2")
        if name == "get_document":
            return {"text": "正文", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    r_partial = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        max_pages=2,
        mcp_fn=paged_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert calls == [None, "p2"]
    assert r_partial["list_exhausted"] is False
    assert r_partial["captured_new"] == 1
    assert r_partial["window"] == ["2026-11-18", "2026-12-02"]

    # 2. Unread article within 14-day window deferred by cap on Day 1 is naturally caught up on Day 2
    store2 = store_mod.Store(root=tmp_path / "s2", code_root=CODE_ROOT)
    seen_windows: list[tuple[str, str]] = []
    fetched_ids: list[str] = []

    def cap_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            seen_windows.append((args["date_from"], args["date_to"]))
            items = [
                {
                    "doc_id": "a_old",
                    "title": "A Old",
                    "publish_time": "2026-11-25 08:00:00",
                    "institution_id": ["INST_A"],
                },
                {
                    "doc_id": "b_old",
                    "title": "B Old",
                    "publish_time": "2026-11-25 09:00:00",
                    "institution_id": ["INST_B"],
                },
            ]
            filtered = [it for it in items if args["date_from"] <= it["publish_time"][:10] <= args["date_to"]]
            return {"results": filtered, "has_more": False, "cursor": None}
        if name == "get_document":
            fetched_ids.append(args["doc_id"])
            return {"text": f"Body {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    r1 = sync_mod.run_sync(
        store=store2,
        accounts_path=acc_file,
        today="2026-12-02",
        max_total=1,
        mcp_fn=cap_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert r1["reads_used"] == 1
    assert r1["deferred_count"] == 1
    assert fetched_ids == ["a_old"]
    assert seen_windows[0] == ("2026-11-18", "2026-12-02")

    # Day 2 (2026-12-03): fixed 14-day window [2026-11-19, 2026-12-03] skips a_old via alias and reads b_old
    r2 = sync_mod.run_sync(
        store=store2,
        accounts_path=acc_file,
        today="2026-12-03",
        max_total=10,
        mcp_fn=cap_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert seen_windows[1] == ("2026-11-19", "2026-12-03")
    assert r2["already_known"] == 1
    assert r2["captured_new"] == 1
    assert fetched_ids == ["a_old", "b_old"]
    assert store2.status()["documents"] == 2


def test_backfill_monthly_slices_and_newly_resolved_account(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "AccA", "institution_id": "INST_A", "enabled": True}],
    )
    catalog = [
        {"doc_id": "a_sep", "title": "Sep", "publish_time": "2026-09-01 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "a_oct_1", "title": "Oct1", "publish_time": "2026-10-01 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "a_oct_2", "title": "Oct2", "publish_time": "2026-10-15 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "a_nov", "title": "Nov", "publish_time": "2026-11-01 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "b_aug", "title": "B Aug", "publish_time": "2026-08-15 09:00:00", "institution_id": ["INST_B"]},
    ]
    fetched_order: list[str] = []
    search_calls: list[dict[str, Any]] = []

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            search_calls.append(dict(args))
            sids = set(args.get("source_ids") or [])
            d_from, d_to = args["date_from"], args["date_to"]
            filtered = [
                it
                for it in catalog
                if it["institution_id"][0] in sids and d_from <= it["publish_time"][:10] <= d_to
            ]
            return {"results": filtered, "has_more": False, "cursor": None}
        if name == "get_document":
            fetched_order.append(args["doc_id"])
            return {"text": f"Backfill {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    # Run 1 (max_reads=2): slices natural months oldest-first (2026-06..2026-12).
    # Completes 2026-06, 2026-07, 2026-08, 2026-09 (reads a_sep), then hits cap mid-2026-10 (reads a_oct_1 only).
    r1 = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        max_reads=2,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert fetched_order == ["a_sep", "a_oct_1"]
    assert r1["status"] == "in_progress"
    completed_r1 = r1["backfill_state"]["completed_months"]
    assert completed_r1["2026-06"] == ["INST_A"]
    assert completed_r1["2026-09"] == ["INST_A"]
    # 2026-10 still had a_oct_2 unread, so it MUST NOT be marked completed!
    assert "2026-10" not in completed_r1
    assert [(c["date_from"], c["date_to"]) for c in search_calls] == [
        ("2026-06-02", "2026-06-30"),
        ("2026-07-01", "2026-07-31"),
        ("2026-08-01", "2026-08-31"),
        ("2026-09-01", "2026-09-30"),
        ("2026-10-01", "2026-10-31"),
    ]

    # Run 2: skips already completed 2026-06..2026-09, resumes 2026-10 (skips a_oct_1 via alias), finishes 2026-10..2026-12.
    search_calls.clear()
    r2 = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        today="2026-12-03",
        max_reads=200,  # clamped to 100
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert r2["read_limit"] == 100
    assert fetched_order == ["a_sep", "a_oct_1", "a_oct_2", "a_nov"]
    assert r2["status"] == "completed"
    assert [(c["date_from"], c["date_to"]) for c in search_calls] == [
        ("2026-10-01", "2026-10-31"),
        ("2026-11-01", "2026-11-30"),
        ("2026-12-01", "2026-12-03"),
    ]
    for m in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12"):
        assert r2["backfill_state"]["completed_months"][m] == ["INST_A"]

    # Add newly resolved INST_B -> re-queries completed months ONLY for INST_B (never INST_A!)
    _write_accounts(
        acc_file,
        [
            {"name": "AccA", "institution_id": "INST_A", "enabled": True},
            {"name": "AccB", "institution_id": "INST_B", "enabled": True},
        ],
    )
    fetched_order.clear()
    search_calls.clear()
    r3 = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        today="2026-12-03",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert fetched_order == ["b_aug"]
    assert r3["status"] == "completed"
    assert all(c["source_ids"] == ["INST_B"] for c in search_calls)
    assert r3["backfill_state"]["completed_months"]["2026-08"] == ["INST_A", "INST_B"]


def test_daily_usage_persistence_same_day_and_first_page_counting(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "AccA", "institution_id": "INST_A", "enabled": True}],
    )
    items = [
        {"doc_id": f"d{i}", "title": f"T{i}", "publish_time": f"2026-12-01 0{i}:00:00", "institution_id": ["INST_A"]}
        for i in range(4)
    ]

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {"results": items, "has_more": False, "cursor": None}
        if name == "get_document":
            if args["doc_id"] == "d0":
                if args["offset"] == 0:
                    return {"text": "Page 1", "content_sha256": "s1", "next_offset": 100, "complete": False}
                # Page 2 fails after page 1 already succeeded -> must still count as 1 read!
                return {"text": "Changed", "content_sha256": "s2", "next_offset": None, "complete": True}
            return {"text": f"Body {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    # Run 1: cap=2. d0 counts on page 0 (even though page 1 fails), d1 counts -> 2 total reads persisted
    r1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        max_per_account=2,
        max_total=2,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert r1["reads_used"] == 2
    assert r1["daily_reads_total"] == 2

    # Run 2 same Shanghai day: quota already exhausted -> 0 reads
    r2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        max_per_account=2,
        max_total=2,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert r2["reads_used"] == 0
    assert r2["daily_reads_total"] == 2


def test_real_image_worker_entry_accepts_wechat_mp_without_research_connector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from PIL import Image

    from src.dalton.capabilities import extra_image_source_ids, extra_research_connector_specs

    _enable_real_wechat_mp_plugin(monkeypatch, tmp_path)

    # 1. Plugin declares both image_source and research_connector
    assert "wechat-mp" in extra_image_source_ids()
    assert any(spec.plugin_name == "dalton-wechat-mp" for spec in extra_research_connector_specs())

    # 2. Enqueue a real wechat-mp image job and run the real research_images.py main() worker entrypoint
    scripts_dir = str(CODE_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_image_ingest
    import research_images

    monkeypatch.setattr(research_images, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(research_images, "ROOT", tmp_path)
    monkeypatch.setattr(research_images, "CODE_ROOT", CODE_ROOT)

    assert "wechat-mp" in research_images.allowed_sources(CODE_ROOT)
    enq = research_images.enqueue(
        "wechat-mp",
        "alphaengine:ae_img_1",
        "tmtb",
        {"doc_id": "ae_img_1"},
        {
            "title": "图表拆解",
            "date": "2026-12-02",
            "original_source": "本分阿卓",
            "parent_document_id": "wxmp:ae_img_1",
        },
        root=tmp_path,
    )
    assert enq["status"] == "queued"

    # Build a valid 200x200 PNG and save it as a local discovered image file
    img_buf = io.BytesIO()
    Image.new("RGB", (200, 200), color=(12, 88, 180)).save(img_buf, format="PNG")
    img_file = tmp_path / "sample_chart.png"
    img_file.write_bytes(img_buf.getvalue())

    def fake_discover(job: dict[str, Any], _store: Any) -> list[dict[str, Any]]:
        assert job["source"] == "wechat-mp"
        return [{"kind": "file", "path": str(img_file), "locator": "html:chart1", "name": "Chart 1"}]

    def fake_embed_img(_self: Any, *, data: bytes | None = None, mime: str | None = None, query: str | None = None):
        vec = np.zeros(research_images.DIMS, dtype=np.float32)
        vec[0] = 1.0
        return vec

    monkeypatch.setattr(research_image_ingest, "discover", fake_discover)
    monkeypatch.setattr(research_images.ImageStore, "embed", fake_embed_img)
    monkeypatch.setattr(sys, "argv", ["research_images.py", "process", "--source", "wechat-mp", "--seconds", "30"])

    rc = research_images.main()
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["indexed"] == 1
    assert payload["pending_jobs"] == 0
    assert payload["jobs"] == [{"source": "wechat-mp", "doc_key": "alphaengine:ae_img_1", "status": "complete"}]


def test_image_enqueue_retry_backlog_drain_and_quota_accounting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = str(CODE_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_image_ingest
    import research_images

    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )
    items = [
        {"doc_id": "ae_i1", "title": "图一", "publish_time": "2026-12-02 09:00:00", "institution_id": ["INST_A"]},
    ]

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {"results": items, "has_more": False, "cursor": None}
        if name == "get_document":
            return {"text": "含图正文内容", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    # 1. Enqueue fails on Run 1 -> document stays image_enqueue_status='pending'
    def failing_enqueuer(**_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("disk_full")

    r1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        image_enqueuer=failing_enqueuer,
        drain_images=False,
    )
    assert r1["captured_new"] == 1
    assert store.status()["pending_image_enqueues"] == 1

    # 2. Run 2 has 0 new articles, idempotently retries pending enqueue, drains backlog, and worker records discovery read
    drain_calls = 0
    img_store = research_images.ImageStore(root=tmp_path, code_root=CODE_ROOT)
    monkeypatch.setattr(
        research_image_ingest,
        "discover",
        create_autospec(research_image_ingest.discover, return_value=[]),
    )

    def real_worker_drainer(
        max_jobs: int,
        *,
        max_discoveries: int | None = None,
        usage_date: str | None = None,
    ) -> dict[str, Any]:
        nonlocal drain_calls
        drain_calls += 1
        return research_image_ingest.process(
            img_store,
            source="wechat-mp",
            seconds=30,
            max_images=48,
            max_jobs=max_jobs,
            max_discoveries=max_discoveries,
            usage_date=usage_date,
        )

    r2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        max_total=40,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        drain_images=True,
        image_drainer=real_worker_drainer,
    )
    assert r2["captured_new"] == 0
    assert r2["image_enqueue"]["enqueued"] == 1
    assert store.status()["pending_image_enqueues"] == 0
    assert drain_calls == 1
    assert r2["image_drain"]["discovery_reads"] == 1
    # 1 text read from Run 1 + 1 HTML discovery read from Run 2 = 2 reads in today's 40-read quota
    assert r2["daily_reads_total"] == 2
    assert store.get_daily_usage("2026-12-02")["image_discover"] == 1


def test_empty_body_marked_no_body_and_never_reread(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )
    doc_calls: list[str] = []

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {"doc_id": "img_only_1", "title": "纯图一", "publish_time": "2026-12-02 09:00:00", "institution_id": ["INST_A"]},
                    {"doc_id": "img_only_2", "title": "纯图二", "publish_time": "2026-12-02 10:00:00", "institution_id": ["INST_A"]},
                ],
                "has_more": False,
                "cursor": None,
            }
        if name == "get_document":
            doc_calls.append(args["doc_id"])
            return {"text": "   ", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    r1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert r1["ok"] is True
    assert r1["no_body_count"] == 2
    assert r1["account_errors"] == {}
    assert store.status()["no_body_documents"] == 2
    # Both pure-image docs got their own image queue jobs (no false body dedup on empty string)
    queue_files = list((tmp_path / "state" / "research-images" / "queue").glob("*.json"))
    assert len(queue_files) == 2

    # Second run skips both without calling get_document
    doc_calls.clear()
    r2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert doc_calls == []
    assert r2["reads_used"] == 0
    assert r2["already_known"] == 2


def test_error_sanitization_same_day_failure_dedup_and_mid_read_disconnect(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "zartbot", "institution_id": "INST_Z", "enabled": True}],
    )
    secret_url = "https://user:supersecret@mcp.internal/api?token=LEAK_ME_NOT"
    alerts: list[dict[str, Any]] = []

    # 1. Failing twice on the SAME Shanghai day keeps consecutive_failures == 1 and sanitizes errors
    def leak_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {"doc_id": "ae_leak", "title": "Err", "publish_time": "2026-12-03 09:00:00", "institution_id": ["INST_Z"]}
                ],
                "has_more": False,
                "cursor": None,
            }
        raise sync_mod.AlphaEngineError(f"SDK crash at {secret_url}")

    def leak_embed(_texts: list[str]) -> list[list[float]]:
        raise RuntimeError(f"Gemini SDK failed at {secret_url}")

    r1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-03",
        mcp_fn=leak_mcp,
        embed_fn=leak_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
        enqueue_images=False,
    )
    r2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-03",
        mcp_fn=leak_mcp,
        embed_fn=leak_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert store.get_sync_states()["INST_Z"]["consecutive_failures"] == 1
    assert alerts == []  # same-day retry must NOT count as 2 consecutive days
    last_sync_raw = (store.home / "last_sync.json").read_text(encoding="utf-8")
    assert "supersecret" not in last_sync_raw and "LEAK_ME_NOT" not in last_sync_raw
    assert "supersecret" not in (store.get_sync_states()["INST_Z"]["last_error"] or "")
    assert r1["account_errors"]["INST_Z"] == [{"doc_id": "ae_leak", "error": "E_OTHER"}]
    assert r2["account_errors"]["INST_Z"] == [{"doc_id": "ae_leak", "error": "E_OTHER"}]

    # Also verify embed error sanitization
    store.capture(
        ae_doc_id="ae_emb_sec",
        institution_id="INST_Z",
        account_name="zartbot",
        title="Emb",
        body="正文",
        publish_date="2026-12-03",
        enqueue_images=False,
    )
    emb = store.index_pending(embed=leak_embed)
    assert emb["ok"] is False
    assert emb["error"] == "E_EMBED_FAILED:RuntimeError"
    assert "LEAK_ME_NOT" not in emb["error"]

    # 2. Mid-read disconnect / auth expiry immediately alerts and stops loop
    store3 = store_mod.Store(root=tmp_path / "s3", code_root=CODE_ROOT)
    alerts.clear()
    fetched: list[str] = []

    def disconnect_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {"doc_id": "d1", "title": "D1", "publish_time": "2026-12-01 09:00:00", "institution_id": ["INST_Z"]},
                    {"doc_id": "d2", "title": "D2", "publish_time": "2026-12-02 09:00:00", "institution_id": ["INST_Z"]},
                    {"doc_id": "d3", "title": "D3", "publish_time": "2026-12-02 10:00:00", "institution_id": ["INST_Z"]},
                ],
                "has_more": False,
                "cursor": None,
            }
        if name == "get_document":
            fetched.append(args["doc_id"])
            if args["doc_id"] == "d1":
                return {"text": "第一篇成功", "next_offset": None, "complete": True, "metadata": {}}
            raise sync_mod.AlphaEngineError(f"E_MCP_UNREACHABLE: connection refused {secret_url}")
        raise AssertionError(name)

    rd = sync_mod.run_sync(
        store=store3,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=disconnect_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert rd["ok"] is False
    assert rd["status"] == "alphaengine_unavailable"
    assert rd["error"] == "E_MCP_UNREACHABLE"
    assert fetched == ["d1", "d2"]  # stopped immediately without trying d3
    assert rd["deferred_count"] == 2  # d2 and d3 left unread
    assert len(alerts) == 1
    assert "LEAK_ME_NOT" not in (alerts[0].get("detail") or "")
    assert store3.status()["indexed_documents"] == 1  # d1 was still embedded


def test_quota_includes_images_and_stops_at_cap_for_sync_and_backfill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = str(CODE_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_image_ingest
    import research_images

    # 1. Daily sync hits full 40/40 text cap -> legacy image discovery STILL gets its own separate daily cap
    #    (module constant DEFAULT_MAX_DAILY_IMAGE_DISCOVERS, default 10), pre-deducts BEFORE worker runs,
    #    passes bounded max_jobs, and stops with quota_exhausted once image cap is reached.
    assert sync_mod.DEFAULT_MAX_DAILY_IMAGE_DISCOVERS == 10
    store = store_mod.Store(root=tmp_path / "daily", code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )
    store.ensure_schema()
    store.record_daily_read("2026-12-02", institution_id="INST_A", count=40)
    for k in ("img_q1", "img_q2", "img_q3"):
        research_images.enqueue(
            "wechat-mp",
            f"alphaengine:{k}",
            "tmtb",
            {"doc_id": k},
            {"title": k, "date": "2026-12-02"},
            root=store.root,
        )

    discovered_docs: list[str] = []
    usage_seen_during_worker: list[tuple[int, int]] = []

    def fake_discover_zero_imgs(job: dict[str, Any], _store: Any) -> list[dict[str, Any]]:
        u = store.get_daily_usage("2026-12-02")
        usage_seen_during_worker.append((u["total"], u["image_discover"]))
        discovered_docs.append(job["doc_key"])
        return []  # 0 images: max_images would NOT stop this, only max_jobs stops it!

    monkeypatch.setattr(research_image_ingest, "discover", fake_discover_zero_imgs)
    img_store = research_images.ImageStore(root=store.root, code_root=CODE_ROOT)
    passed_max_jobs: list[int] = []

    def bounded_drainer(
        max_jobs: int,
        *,
        max_discoveries: int | None = None,
        usage_date: str | None = None,
    ) -> dict[str, Any]:
        passed_max_jobs.append(max_jobs)
        return research_image_ingest.process(
            img_store,
            source="wechat-mp",
            seconds=30,
            max_images=48,
            max_jobs=max_jobs,
            max_discoveries=max_discoveries,
            usage_date=usage_date,
        )

    def empty_mcp(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        return {"results": [], "has_more": False, "cursor": None}

    with monkeypatch.context() as mp:
        mp.setattr(sync_mod, "DEFAULT_MAX_DAILY_IMAGE_DISCOVERS", 2)
        r1 = sync_mod.run_sync(
            store=store,
            accounts_path=acc_file,
            today="2026-12-02",
            max_total=40,
            mcp_fn=empty_mcp,
            embed_fn=_fake_embed,
            drain_images=True,
            image_drainer=bounded_drainer,
        )
        assert passed_max_jobs == [2]
        # Worker writes +1 into daily ledger under worker.lock right BEFORE each discover() call!
        assert usage_seen_during_worker == [(41, 1), (42, 2)]
        assert len(discovered_docs) == 2  # only 2 of 3 jobs processed
        assert r1["daily_reads_total"] == 42
        assert store.get_daily_usage("2026-12-02")["image_discover"] == 2
        assert r1["image_drain"]["max_jobs"] == 2
        assert r1["image_drain"]["discovery_reads"] == 2

        # Second sync same day (image_discover 2/2): remaining image quota is 0 -> worker NOT called at all
        r2 = sync_mod.run_sync(
            store=store,
            accounts_path=acc_file,
            today="2026-12-02",
            max_total=40,
            mcp_fn=empty_mcp,
            embed_fn=_fake_embed,
            drain_images=True,
            image_drainer=bounded_drainer,
        )
        assert passed_max_jobs == [2]  # not invoked again
        assert r2["image_drain"]["reason"] == "quota_exhausted"
        assert r2["daily_reads_total"] == 42

    # 2. Default module constant (10) works after text hits 40/40 without starving legacy image discovery.
    store_default = store_mod.Store(root=tmp_path / "daily_default", code_root=CODE_ROOT)
    acc_default = _write_accounts(
        tmp_path / "accounts_default.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True, "max_daily_reads": 50}],
    )
    catalog_45 = [
        {
            "doc_id": f"art_{i:02d}",
            "title": f"Article {i}",
            "publish_time": f"2026-12-02 08:{i:02d}:00",
            "institution_id": ["INST_A"],
        }
        for i in range(45)
    ]

    def full_day_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {"results": catalog_45, "has_more": False, "cursor": None}
        if name == "get_document":
            return {"text": f"正文 {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    default_img_store = research_images.ImageStore(root=store_default.root, code_root=CODE_ROOT)
    default_drainer_calls: list[int] = []

    def default_worker_drainer(
        max_jobs: int,
        *,
        max_discoveries: int | None = None,
        usage_date: str | None = None,
    ) -> dict[str, Any]:
        default_drainer_calls.append(max_jobs)
        return research_image_ingest.process(
            default_img_store,
            source="wechat-mp",
            seconds=30,
            max_images=48,
            max_jobs=max_jobs,
            max_discoveries=max_discoveries,
            usage_date=usage_date,
        )

    r_full = sync_mod.run_sync(
        store=store_default,
        accounts_path=acc_default,
        today="2026-12-02",
        mcp_fn=full_day_mcp,
        embed_fn=_fake_embed,
        enqueue_images=True,
        drain_images=True,
        image_drainer=default_worker_drainer,
    )
    assert r_full["reads_used"] == 40  # text cap remains 40
    assert r_full["deferred_count"] == 5
    assert default_drainer_calls == [sync_mod.DEFAULT_MAX_DAILY_IMAGE_DISCOVERS]  # 10 images still drained!
    assert r_full["image_drain"]["discovery_reads"] == 10
    assert r_full["daily_reads_total"] == 50  # 40 text + 10 image_discover recorded by worker
    assert store_default.get_daily_usage("2026-12-02")["image_discover"] == 10

    # 3. Both active and already_completed backfill reserve daily image discovery quota for daily sync
    #    (0 discoveries consumed by backfill); same-day sync still gets the full daily cap and stops at cap.
    bf_store = store_mod.Store(root=tmp_path / "bf", code_root=CODE_ROOT)
    bf_img_store = research_images.ImageStore(root=bf_store.root, code_root=CODE_ROOT)
    bf_catalog = [
        {"doc_id": "bf_1", "title": "BF1", "publish_time": "2026-11-01 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "bf_2", "title": "BF2", "publish_time": "2026-11-02 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "bf_3", "title": "BF3", "publish_time": "2026-11-03 09:00:00", "institution_id": ["INST_A"]},
    ]

    def bf_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            d_from, d_to = args["date_from"], args["date_to"]
            filtered = [it for it in bf_catalog if d_from <= it["publish_time"][:10] <= d_to]
            return {"results": filtered, "has_more": False, "cursor": None}
        if name == "get_document":
            return {"text": f"Body {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    bf_drainer_calls: list[int] = []

    def bf_worker_drainer(
        max_jobs: int,
        *,
        max_discoveries: int | None = None,
        usage_date: str | None = None,
    ) -> dict[str, Any]:
        bf_drainer_calls.append(max_jobs)
        return research_image_ingest.process(
            bf_img_store,
            source="wechat-mp",
            seconds=30,
            max_images=sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES,
            max_jobs=max_jobs,
            max_discoveries=max_discoveries,
            usage_date=usage_date,
        )

    with monkeypatch.context() as mp:
        mp.setattr(sync_mod, "DEFAULT_MAX_DAILY_IMAGE_DISCOVERS", 2)
        # Active backfill run 1 (2/2 text reads): consumes 0 image_discover quota so daily sync keeps its budget
        rb = sync_mod.run_backfill(
            store=bf_store,
            accounts_path=acc_file,
            since="2026-11-01",
            today="2026-11-30",
            max_reads=2,
            mcp_fn=bf_mcp,
            embed_fn=_fake_embed,
            enqueue_images=True,
            drain_images=True,
            image_drainer=bf_worker_drainer,
        )
        assert rb["status"] == "in_progress"
        assert rb["text_reads_used"] == 2
        assert rb["image_reads_used"] == 0
        assert rb["reads_used"] == 2
        assert bf_drainer_calls == []
        assert bf_store.get_daily_usage("2026-11-30")["image_discover"] == 0

        # Active backfill run 2 finishes remaining 1 article -> still reserves discovery quota
        rb2 = sync_mod.run_backfill(
            store=bf_store,
            accounts_path=acc_file,
            since="2026-11-01",
            today="2026-11-30",
            max_reads=2,
            mcp_fn=bf_mcp,
            embed_fn=_fake_embed,
            enqueue_images=True,
            drain_images=True,
            image_drainer=bf_worker_drainer,
        )
        assert rb2["status"] == "completed"
        assert rb2["text_reads_used"] == 1
        assert rb2["image_reads_used"] == 0
        assert bf_drainer_calls == []
        assert bf_store.get_daily_usage("2026-11-30")["image_discover"] == 0

        # already_completed backfill shares the same backfill discovery cap (0) -> consumes 0 discovery quota
        rb3 = sync_mod.run_backfill(
            store=bf_store,
            accounts_path=acc_file,
            since="2026-11-01",
            today="2026-11-30",
            max_reads=2,
            mcp_fn=bf_mcp,
            embed_fn=_fake_embed,
            enqueue_images=True,
            drain_images=True,
            image_drainer=bf_worker_drainer,
        )
        assert rb3["status"] == "already_completed"
        assert rb3["text_reads_used"] == 0
        assert rb3["image_reads_used"] == 0
        assert bf_drainer_calls == []
        assert rb3["image_drain"]["reason"] == "quota_exhausted"
        assert bf_store.get_daily_usage("2026-11-30")["image_discover"] == 0

        # Same-day daily sync after already_completed backfill still gets the full cap (2/2), then stops at cap
        rs_after_bf = sync_mod.run_sync(
            store=bf_store,
            accounts_path=acc_file,
            today="2026-11-30",
            mcp_fn=empty_mcp,
            embed_fn=_fake_embed,
            enqueue_images=True,
            drain_images=True,
            image_drainer=bf_worker_drainer,
        )
        assert rs_after_bf["image_drain"]["discovery_reads"] == 2
        assert bf_drainer_calls == [2]
        assert bf_store.get_daily_usage("2026-11-30")["image_discover"] == 2

        rs_after_bf2 = sync_mod.run_sync(
            store=bf_store,
            accounts_path=acc_file,
            today="2026-11-30",
            mcp_fn=empty_mcp,
            embed_fn=_fake_embed,
            enqueue_images=True,
            drain_images=True,
            image_drainer=bf_worker_drainer,
        )
        assert bf_drainer_calls == [2]
        assert rs_after_bf2["image_drain"]["reason"] == "quota_exhausted"


def test_transport_errors_http_401_whitelist_and_adjacent_failure_days(tmp_path: Path) -> None:
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "zartbot", "institution_id": "INST_Z", "enabled": True}],
    )

    # 1. Whitelist enforcement for unknown error codes and unknown auth statuses
    assert sync_mod.classify_error_code("E_CUSTOM_SECRET_LEAK: something") == "E_OTHER"
    assert sync_mod.classify_error_code(http.client.IncompleteRead(b"part")) == "E_MCP_UNREACHABLE"
    assert sync_mod.classify_error_code(ConnectionResetError("reset")) == "E_MCP_UNREACHABLE"
    assert sync_mod.classify_error_code(TimeoutError("timed out")) == "E_MCP_UNREACHABLE"
    assert sync_mod.classify_error_code("E_UPSTREAM_HTTP: 401") == "E_AUTH_REQUIRED"
    assert sync_mod.classify_error_code("HTTP 403") == "E_AUTH_REQUIRED"
    assert sync_mod.classify_auth_status("WEIRD_SECRET_TOKEN_STATE") == "unknown"
    ok_auth, status_auth, err_auth = sync_mod.check_auth_ready(lambda _n, _a: {"status": "WEIRD_SECRET_TOKEN_STATE"})
    assert (ok_auth, status_auth, err_auth) == (False, "unknown", "E_OTHER")

    # 2. IncompleteRead mid-read -> E_MCP_UNREACHABLE, immediate alert & stop (sync)
    store_ir = store_mod.Store(root=tmp_path / "ir", code_root=CODE_ROOT)
    ir_alerts: list[dict[str, Any]] = []
    ir_fetched: list[str] = []

    def incomplete_read_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {"doc_id": "d1", "title": "D1", "publish_time": "2026-12-01 09:00:00", "institution_id": ["INST_Z"]},
                    {"doc_id": "d2", "title": "D2", "publish_time": "2026-12-02 09:00:00", "institution_id": ["INST_Z"]},
                ],
                "has_more": False,
                "cursor": None,
            }
        ir_fetched.append(args["doc_id"])
        raise http.client.IncompleteRead(b"partial_chunk")

    r_ir = sync_mod.run_sync(
        store=store_ir,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=incomplete_read_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (ir_alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert r_ir["ok"] is False
    assert r_ir["status"] == "alphaengine_unavailable"
    assert r_ir["error"] == "E_MCP_UNREACHABLE"
    assert ir_fetched == ["d1"]  # stopped immediately without trying d2
    assert len(ir_alerts) == 1
    assert "E_MCP_UNREACHABLE" in (ir_alerts[0].get("detail") or "")

    # 3. Upstream HTTP 401 (both HTTPError 401 and E_UPSTREAM_HTTP: 401 without login keywords) -> login alert & stop
    for exc_factory in (
        lambda: urllib.error.HTTPError("http://127.0.0.1:8950/mcp", 401, "Unauthorized", {}, None),
        lambda: sync_mod.AlphaEngineError("E_UPSTREAM_HTTP: 401"),
        lambda: sync_mod.AlphaEngineError("HTTP 403"),
    ):
        store_401 = store_mod.Store(root=tmp_path / f"auth_{id(exc_factory)}", code_root=CODE_ROOT)
        auth_alerts: list[dict[str, Any]] = []
        auth_fetched: list[str] = []

        def auth_fail_mcp(name: str, args: dict[str, Any], _factory=exc_factory) -> dict[str, Any]:
            if name == "auth_status":
                return {"status": "ready"}
            if name == "search_library":
                return {
                    "results": [
                        {"doc_id": "a1", "title": "A1", "publish_time": "2026-12-01 09:00:00", "institution_id": ["INST_Z"]},
                        {"doc_id": "a2", "title": "A2", "publish_time": "2026-12-02 09:00:00", "institution_id": ["INST_Z"]},
                    ],
                    "has_more": False,
                    "cursor": None,
                }
            auth_fetched.append(args["doc_id"])
            raise _factory()

        r_401 = sync_mod.run_sync(
            store=store_401,
            accounts_path=acc_file,
            today="2026-12-02",
            mcp_fn=auth_fail_mcp,
            embed_fn=_fake_embed,
            alert_sender=lambda p: (auth_alerts.append(p), True)[1],
            enqueue_images=False,
        )
        assert r_401["ok"] is False
        assert r_401["status"] == "alphaengine_unavailable"
        assert r_401["error"] == "E_AUTH_REQUIRED"
        assert auth_fetched == ["a1"]  # stopped immediately
        assert auth_alerts == [{"code": "alphaengine_login_required"}]

    # 4. Consecutive failures ONLY count adjacent Shanghai calendar days (and same-day deferral preserves failure_dates)
    store_cf = store_mod.Store(root=tmp_path / "cf", code_root=CODE_ROOT)
    cf_alerts: list[dict[str, Any]] = []

    def err_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {"doc_id": "bad_doc", "title": "Bad", "publish_time": args["date_to"] + " 09:00:00", "institution_id": ["INST_Z"]}
                ],
                "has_more": False,
                "cursor": None,
            }
        raise sync_mod.AlphaEngineError("E_MCP_TOOL_ERROR")

    # Day 1 (2026-12-01): fails -> failure_dates=['2026-12-01'], streak=1, no alert
    sync_mod.run_sync(
        store=store_cf,
        accounts_path=acc_file,
        today="2026-12-01",
        max_total=1,
        mcp_fn=err_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (cf_alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert store_cf.get_sync_states()["INST_Z"]["failure_dates"] == ["2026-12-01"]
    assert store_cf.get_sync_states()["INST_Z"]["consecutive_failures"] == 1
    assert cf_alerts == []

    # Day 2 (2026-12-02) skipped; Day 3 (2026-12-03) fails -> NOT adjacent -> streak=1, NO alert!
    sync_mod.run_sync(
        store=store_cf,
        accounts_path=acc_file,
        today="2026-12-03",
        max_total=1,
        mcp_fn=err_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (cf_alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert store_cf.get_sync_states()["INST_Z"]["failure_dates"] == ["2026-12-01", "2026-12-03"]
    assert store_cf.get_sync_states()["INST_Z"]["consecutive_failures"] == 1
    assert cf_alerts == []

    # Same-day retry on 2026-12-03 hits daily cap (1/1) -> defers only, MUST NOT clear 2026-12-03 failure!
    sync_mod.run_sync(
        store=store_cf,
        accounts_path=acc_file,
        today="2026-12-03",
        max_total=1,
        mcp_fn=err_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (cf_alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert store_cf.get_sync_states()["INST_Z"]["failure_dates"] == ["2026-12-01", "2026-12-03"]
    assert cf_alerts == []

    # Day 4 (2026-12-04): adjacent to 2026-12-03 -> streak=2 -> ALERTS!
    sync_mod.run_sync(
        store=store_cf,
        accounts_path=acc_file,
        today="2026-12-04",
        max_total=1,
        mcp_fn=err_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (cf_alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert store_cf.get_sync_states()["INST_Z"]["failure_dates"] == ["2026-12-01", "2026-12-03", "2026-12-04"]
    assert store_cf.get_sync_states()["INST_Z"]["consecutive_failures"] == 2
    assert len(cf_alerts) == 1
    assert "zartbot" in cf_alerts[0]["detail"]


def test_subprocess_image_worker_starts_without_pyyaml(tmp_path: Path) -> None:
    # Block `yaml` import in a real subprocess to mirror the company-wiki venv without PyYAML.
    blocker_dir = tmp_path / "no_yaml"
    blocker_dir.mkdir(parents=True, exist_ok=True)
    (blocker_dir / "yaml.py").write_text("raise ModuleNotFoundError(\"No module named 'yaml'\")\n", encoding="utf-8")

    env = dict(os.environ)
    env["DALTON_EXTRA_PLUGINS_DIR"] = str(CODE_ROOT / "extra_plugins")
    env["DALTON_RESEARCH_CODE"] = str(CODE_ROOT)
    env["DALTON_RESEARCH_HOME"] = str(tmp_path / "research_home")
    env["APP_ENV"] = "everflow"
    env["DALTON_RESEARCH_HOST_URL"] = "http://127.0.0.1:8951"
    env.pop("DALTON_PROFILE", None)
    env.pop("DALTON_PLUGIN_WECHAT_MP_ENABLED", None)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{blocker_dir}{os.pathsep}{existing_pp}" if existing_pp else str(blocker_dir)

    proc = subprocess.run(
        [
            sys.executable,
            str(CODE_ROOT / "scripts" / "research_images.py"),
            "process",
            "--source",
            "wechat-mp",
            "--seconds",
            "15",
            "--max-jobs",
            "1",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["status"] == "ok"
    assert payload["pending_jobs"] == 0


def test_mcp_call_transport_and_http_auth_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResp:
        def __init__(self, payload: bytes | Exception):
            self._payload = payload

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def read(self, *_args: Any) -> bytes:
            if isinstance(self._payload, Exception):
                raise self._payload
            return self._payload

    def _run_with(effect: Any) -> None:
        class _Opener:
            def open(self, _req: Any, timeout: int = 10) -> Any:
                _ = timeout
                if isinstance(effect, Exception):
                    raise effect
                return effect

        monkeypatch.setattr(sync_mod.urllib.request, "build_opener", lambda *_a, **_kw: _Opener())
        sync_mod.mcp_call("get_document", {"doc_id": "x"}, retry_delays=())

    # IncompleteRead during resp.read() -> E_MCP_UNREACHABLE
    with pytest.raises(sync_mod.AlphaEngineError, match="^E_MCP_UNREACHABLE$"):
        _run_with(_FakeResp(http.client.IncompleteRead(b"truncated")))

    # ConnectionResetError & TimeoutError -> E_MCP_UNREACHABLE
    with pytest.raises(sync_mod.AlphaEngineError, match="^E_MCP_UNREACHABLE$"):
        _run_with(ConnectionResetError("reset by peer"))
    with pytest.raises(sync_mod.AlphaEngineError, match="^E_MCP_UNREACHABLE$"):
        _run_with(TimeoutError("read timed out"))

    # HTTP 401 and 403 -> E_AUTH_REQUIRED
    for code in (401, 403):
        with pytest.raises(sync_mod.AlphaEngineError, match="^E_AUTH_REQUIRED$"):
            _run_with(urllib.error.HTTPError("http://127.0.0.1:8950/mcp", code, "Auth", {}, None))

    # Non-JSON response -> E_MCP_INVALID_RESPONSE
    with pytest.raises(sync_mod.AlphaEngineError, match="^E_MCP_INVALID_RESPONSE$"):
        _run_with(_FakeResp(b"not-json"))


def test_attribution_fallback_by_name_and_unattributed_blocks_month_completion(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [
            {"name": "本分阿卓", "institution_id": "INST_A", "enabled": True},
            {"name": "午夜巴黎 v", "institution_id": "INST_P", "enabled": True},
        ],
    )

    # 1. Daily sync: missing institution_id matches institution_name/sources (strip spaces, ignore case);
    #    unmatched item is counted in unattributed_count.
    store_sync = store_mod.Store(root=tmp_path / "sync", code_root=CODE_ROOT)

    def sync_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {
                        "doc_id": "d_by_sources",
                        "title": "按 sources 匹配",
                        "publish_time": "2026-12-01 09:00:00",
                        "sources": [" 本分阿卓 "],
                    },
                    {
                        "doc_id": "d_by_inst_name",
                        "title": "按 institution_name 匹配",
                        "publish_time": "2026-12-02 09:00:00",
                        "institution_name": "午夜巴黎V",
                    },
                    {
                        "doc_id": "d_unknown",
                        "title": "未知来源",
                        "publish_time": "2026-12-02 10:00:00",
                        "sources": ["神秘未知号"],
                    },
                ],
                "has_more": False,
                "cursor": None,
            }
        if name == "get_document":
            return {"text": f"Body {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    res_sync = sync_mod.run_sync(
        store=store_sync,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=sync_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert res_sync["ok"] is True
    assert res_sync["found"] == 2
    assert res_sync["captured_new"] == 2
    assert res_sync["unattributed_count"] == 1
    with store_sync.connect() as conn:
        rows = {
            r["ae_doc_id"]: (r["institution_id"], r["account_name"])
            for r in conn.execute("SELECT ae_doc_id, institution_id, account_name FROM documents").fetchall()
        }
    assert rows["d_by_sources"] == ("INST_A", "本分阿卓")
    assert rows["d_by_inst_name"] == ("INST_P", "午夜巴黎 v")

    # 2. Backfill: month with unattributed search result logs warning and is NOT marked completed.
    store_bf = store_mod.Store(root=tmp_path / "bf", code_root=CODE_ROOT)

    def bf_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            d_from = args["date_from"]
            if d_from.startswith("2026-10"):
                return {
                    "results": [
                        {
                            "doc_id": "bf_oct_ok",
                            "title": "Oct OK",
                            "publish_time": "2026-10-10 09:00:00",
                            "sources": ["本分阿卓"],
                        },
                        {
                            "doc_id": "bf_oct_unattr",
                            "title": "Oct Unattributed",
                            "publish_time": "2026-10-11 09:00:00",
                            "sources": ["对不上的号"],
                        },
                    ],
                    "has_more": False,
                    "cursor": None,
                }
            if d_from.startswith("2026-11"):
                return {
                    "results": [
                        {
                            "doc_id": "bf_nov_ok",
                            "title": "Nov OK",
                            "publish_time": "2026-11-10 09:00:00",
                            "sources": ["午夜巴黎V"],
                        }
                    ],
                    "has_more": False,
                    "cursor": None,
                }
            return {"results": [], "has_more": False, "cursor": None}
        if name == "get_document":
            return {"text": f"BF {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    with caplog.at_level("WARNING"):
        res_bf = sync_mod.run_backfill(
            store=store_bf,
            accounts_path=acc_file,
            since="2026-10-01",
            today="2026-11-30",
            mcp_fn=bf_mcp,
            embed_fn=_fake_embed,
            enqueue_images=False,
        )
    assert res_bf["unattributed_count"] == 1
    assert res_bf["captured_new"] == 2
    assert res_bf["status"] == "in_progress"
    completed = res_bf["backfill_state"]["completed_months"]
    assert "2026-10" not in completed
    assert completed["2026-11"] == ["INST_A", "INST_P"]
    assert any("2026-10" in rec.message and "unattributed" in rec.message for rec in caplog.records)


def test_persistent_no_access_exit_vs_quota_stop(tmp_path: Path) -> None:
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )

    # 1. Daily sync: 2 consecutive runs with 无查看权限 (without quota wording) marks no_access & unblocks next doc
    store_sync = store_mod.Store(root=tmp_path / "sync", code_root=CODE_ROOT)
    sync_calls: list[str] = []
    alerts: list[dict[str, Any]] = []

    def no_access_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {"doc_id": "doc_locked", "title": "无权限篇", "publish_time": "2026-12-01 09:00:00", "institution_id": ["INST_A"]},
                    {"doc_id": "doc_after", "title": "后续正常篇", "publish_time": "2026-12-02 09:00:00", "institution_id": ["INST_A"]},
                ],
                "has_more": False,
                "cursor": None,
            }
        if name == "get_document":
            sync_calls.append(args["doc_id"])
            if args["doc_id"] == "doc_locked":
                raise sync_mod.AlphaEngineError("无查看权限，请联系管理员开通")
            return {"text": "正常文章正文", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    r1 = sync_mod.run_sync(
        store=store_sync,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=no_access_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
    )
    assert r1["ok"] is True
    assert r1["quota_hit"] is False
    assert r1["no_access_count"] == 0
    assert r1["captured_new"] == 0
    assert sync_calls == ["doc_locked"]
    assert alerts == []
    assert store_sync.status()["documents"] == 0

    r2 = sync_mod.run_sync(
        store=store_sync,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=no_access_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
    )
    assert r2["ok"] is True
    assert r2["no_access_count"] == 1
    assert r2["captured_new"] == 1
    assert sync_calls == ["doc_locked", "doc_locked", "doc_after"]
    assert alerts == []
    st = store_sync.status()
    assert st["no_access_documents"] == 1
    assert st["indexed_documents"] == 1
    # doc_locked was NOT enqueued for images
    queue_files = list((store_sync.root / "state" / "research-images" / "queue").glob("*.json"))
    assert len(queue_files) == 1
    assert json.loads(queue_files[0].read_text(encoding="utf-8"))["doc_key"] == "alphaengine:doc_after"

    # Run 3: doc_locked is already recorded as no_access -> skipped with 0 reads
    sync_calls.clear()
    r3 = sync_mod.run_sync(
        store=store_sync,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=no_access_mcp,
        embed_fn=_fake_embed,
    )
    assert sync_calls == []
    assert r3["reads_used"] == 0

    # 2. Backfill: 2nd run marks no_access, reads subsequent article, and completes the month
    store_bf = store_mod.Store(root=tmp_path / "bf", code_root=CODE_ROOT)
    bf_r1 = sync_mod.run_backfill(
        store=store_bf,
        accounts_path=acc_file,
        since="2026-12-01",
        today="2026-12-02",
        mcp_fn=no_access_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert bf_r1["status"] == "in_progress"
    assert bf_r1["no_access_count"] == 0
    assert "2026-12" not in bf_r1["backfill_state"]["completed_months"]

    bf_r2 = sync_mod.run_backfill(
        store=store_bf,
        accounts_path=acc_file,
        since="2026-12-01",
        today="2026-12-02",
        mcp_fn=no_access_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert bf_r2["status"] == "completed"
    assert bf_r2["no_access_count"] == 1
    assert bf_r2["captured_new"] == 1
    assert bf_r2["backfill_state"]["completed_months"]["2026-12"] == ["INST_A"]

    # 3. Quota wording ("无查看权限或额度已达上限") still stops for the day and NEVER marks no_access
    store_q = store_mod.Store(root=tmp_path / "quota", code_root=CODE_ROOT)

    def quota_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {"doc_id": "doc_q", "title": "额度停", "publish_time": "2026-12-02 09:00:00", "institution_id": ["INST_A"]},
                ],
                "has_more": False,
                "cursor": None,
            }
        raise sync_mod.AlphaEngineError("无查看权限或额度已达上限")

    for _ in range(2):
        rq = sync_mod.run_sync(
            store=store_q,
            accounts_path=acc_file,
            today="2026-12-02",
            mcp_fn=quota_mcp,
            embed_fn=_fake_embed,
            enqueue_images=False,
        )
        assert rq["quota_hit"] is True
        assert rq["no_access_count"] == 0
    assert store_q.status()["no_access_documents"] == 0


def test_image_worker_mcp_auth_and_transport_error_halts_preserves_attempts_and_alerts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts_dir = str(CODE_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_image_ingest
    import research_images

    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )

    def empty_mcp(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        return {"results": [], "has_more": False, "cursor": None}

    for label, exc_factory, expected_code, expected_alert_code in (
        (
            "http401",
            lambda: urllib.error.HTTPError("http://127.0.0.1:8950/mcp", 401, "Unauthorized", {}, None),
            "E_AUTH_REQUIRED",
            "alphaengine_login_required",
        ),
        (
            "transport",
            lambda: http.client.IncompleteRead(b"cut"),
            "E_MCP_UNREACHABLE",
            "backup_failed",
        ),
    ):
        case_root = tmp_path / label
        store = store_mod.Store(root=case_root, code_root=CODE_ROOT)
        store.ensure_schema()
        for k in ("img_a", "img_b"):
            research_images.enqueue(
                "wechat-mp",
                f"alphaengine:{k}",
                "tmtb",
                {"doc_id": k},
                {"title": k, "date": "2026-12-02"},
                root=case_root,
            )

        attempted_docs: list[str] = []

        def fake_discover(
            job: dict[str, Any], _store: Any, _attempted: list[str] = attempted_docs
        ) -> list[dict[str, Any]]:
            _attempted.append(job["doc_key"])
            # Go through real research_image_ingest.mcp() to verify HTTP 401 / transport classification
            research_image_ingest.mcp("download_document", {"doc_id": job["payload"]["doc_id"]})
            return []

        def failing_urlopen(_req: Any, timeout: int = 35, _factory: Any = exc_factory) -> Any:
            _ = timeout
            raise _factory()

        monkeypatch.setattr(research_image_ingest, "discover", fake_discover)
        monkeypatch.setattr(research_image_ingest.urllib.request, "urlopen", failing_urlopen)

        img_store = research_images.ImageStore(root=case_root, code_root=CODE_ROOT)
        alerts: list[dict[str, Any]] = []

        res = sync_mod.run_sync(
            store=store,
            accounts_path=acc_file,
            today="2026-12-02",
            mcp_fn=empty_mcp,
            embed_fn=_fake_embed,
            alert_sender=lambda p, _alerts=alerts: (_alerts.append(p), True)[1],
            drain_images=True,
            image_drainer=lambda mj, _img_store=img_store: research_image_ingest.process(
                _img_store, source="wechat-mp", seconds=30, max_images=48, max_jobs=mj
            ),
        )
        # Worker stopped after the 1st job and returned whitelisted error code
        assert len(attempted_docs) == 1
        assert res["image_drain"]["ok"] is False
        assert res["image_drain"]["error"] == expected_code
        # Sync side treated it as alphaengine_unavailable and sent ops alert
        assert res["ok"] is False
        assert res["status"] == "alphaengine_unavailable"
        assert res["error"] == expected_code
        assert len(alerts) == 1
        assert alerts[0]["code"] == expected_alert_code
        if expected_code == "E_MCP_UNREACHABLE":
            assert "E_MCP_UNREACHABLE" in (alerts[0].get("detail") or "")

        # Failed job did NOT increment attempts -> automatically retried after recovery!
        queue_jobs = [
            json.loads(qf.read_text(encoding="utf-8"))
            for qf in (case_root / "state" / "research-images" / "queue").glob("*.json")
        ]
        assert all(j["attempts"] == 0 for j in queue_jobs)
        errored = [j for j in queue_jobs if j.get("error") == expected_code]
        assert len(errored) == 1

        # Recovery: normal drain without retry=True picks up both jobs and completes them
        monkeypatch.setattr(research_image_ingest, "discover", lambda _job, _store: [])
        recovered = research_image_ingest.process(img_store, source="wechat-mp", seconds=30, max_images=48, max_jobs=10)
        assert recovered["ok"] is True
        assert recovered["pending_jobs"] == 0
        assert len(recovered["jobs"]) == 2


def test_pagination_has_more_without_cursor_not_exhausted(tmp_path: Path) -> None:
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )

    def broken_page_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {
                        "doc_id": "doc_p1",
                        "title": "缺游标页",
                        "publish_time": "2026-11-15 09:00:00",
                        "institution_id": ["INST_A"],
                    }
                ],
                "has_more": True,
                "cursor": None,
            }
        if name == "get_document":
            return {"text": "正文", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    # Daily sync reports list_exhausted=False
    store_s = store_mod.Store(root=tmp_path / "sync", code_root=CODE_ROOT)
    rs = sync_mod.run_sync(
        store=store_s,
        accounts_path=acc_file,
        today="2026-11-20",
        mcp_fn=broken_page_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert rs["list_exhausted"] is False
    assert rs["captured_new"] == 1

    # Backfill does NOT mark month completed when has_more=True and cursor is missing
    store_b = store_mod.Store(root=tmp_path / "bf", code_root=CODE_ROOT)
    rb = sync_mod.run_backfill(
        store=store_b,
        accounts_path=acc_file,
        since="2026-11-01",
        today="2026-11-20",
        mcp_fn=broken_page_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert rb["list_exhausted"] is False
    assert rb["status"] == "in_progress"
    assert "2026-11" not in rb["backfill_state"]["completed_months"]


def test_account_errors_structured_doc_id_cannot_bypass_whitelist(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "zartbot", "institution_id": "INST_Z", "enabled": True}],
    )
    tricky_doc_id = "bad_doc: E_FAKE_INJECTED: token=SECRET123"
    alerts: list[dict[str, Any]] = []

    def tricky_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {
                        "doc_id": tricky_doc_id,
                        "title": "Tricky",
                        "publish_time": args["date_to"] + " 09:00:00",
                        "institution_id": ["INST_Z"],
                    }
                ],
                "has_more": False,
                "cursor": None,
            }
        raise sync_mod.AlphaEngineError("unexpected parser crash")

    r1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-01",
        mcp_fn=tricky_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert r1["account_errors"]["INST_Z"] == [{"doc_id": tricky_doc_id, "error": "E_OTHER"}]
    assert store.get_sync_states()["INST_Z"]["last_error"] == "E_OTHER"

    r2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        mcp_fn=tricky_mcp,
        embed_fn=_fake_embed,
        alert_sender=lambda p: (alerts.append(p), True)[1],
        enqueue_images=False,
    )
    assert r2["account_errors"]["INST_Z"] == [{"doc_id": tricky_doc_id, "error": "E_OTHER"}]
    assert store.get_sync_states()["INST_Z"]["last_error"] == "E_OTHER"
    assert len(alerts) == 1
    detail = alerts[0].get("detail") or ""
    assert "E_OTHER" in detail
    assert "E_FAKE_INJECTED" not in detail
    assert "SECRET123" not in detail


def test_sync_populates_image_items_from_get_document_and_drains_without_detail_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import Image

    scripts_dir = str(CODE_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_image_ingest
    import research_images

    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )
    store.ensure_schema()

    # Seed one legacy job (no 'items') and exhaust today's legacy image discovery cap (10/10)
    # to prove pre-discovered jobs neither consume discovery quota nor invoke discover().
    research_images.enqueue(
        "wechat-mp",
        "alphaengine:legacy_no_items",
        "tmtb",
        {"doc_id": "legacy_no_items"},
        {"title": "Legacy", "date": "2026-12-01"},
        root=tmp_path,
    )
    store.record_daily_read("2026-12-07", count=sync_mod.DEFAULT_MAX_DAILY_IMAGE_DISCOVERS, is_image_discover=True)

    get_doc_calls: list[dict[str, Any]] = []
    img_url = "https://mmbiz.qpic.cn/chart_pre_discovered.png?wx_fmt=png"

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            return {
                "results": [
                    {
                        "doc_id": "doc_with_img",
                        "title": "含图新文",
                        "publish_time": "2026-12-07 09:00:00",
                        "institution_id": ["INST_A"],
                    },
                    {
                        "doc_id": "doc_no_img",
                        "title": "无图新文",
                        "publish_time": "2026-12-07 09:30:00",
                        "institution_id": ["INST_A"],
                    },
                ],
                "has_more": False,
                "cursor": None,
            }
        if name == "get_document":
            get_doc_calls.append(dict(args))
            if args["doc_id"] == "doc_with_img":
                return {
                    "text": "含图正文",
                    "next_offset": None,
                    "complete": True,
                    "metadata": {},
                    "image_urls": [img_url, img_url],
                }
            return {
                "text": "无图正文",
                "next_offset": None,
                "complete": True,
                "metadata": {},
                "image_urls": [],
            }
        raise AssertionError(name)

    png_buf = io.BytesIO()
    Image.new("RGB", (200, 160), color=(20, 110, 200)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    discover_stub = create_autospec(research_image_ingest.discover, side_effect=AssertionError("discover must not run"))
    download_stub = create_autospec(research_image_ingest.download_image, return_value=png_bytes)
    monkeypatch.setattr(research_image_ingest, "discover", discover_stub)
    monkeypatch.setattr(research_image_ingest, "download_image", download_stub)

    img_store = research_images.ImageStore(root=tmp_path, code_root=CODE_ROOT)
    img_store.embed = create_autospec(img_store.embed, return_value=np.ones(research_images.DIMS, dtype=np.float32))
    monkeypatch.setattr(research_images, "allowed_sources", lambda *_a, **_kw: ("company-wiki", "sales-notes", "tmtb", "funda-ai", "wechat-mp"))

    def real_drainer(
        max_jobs: int,
        *,
        max_discoveries: int | None = None,
        usage_date: str | None = None,
    ) -> dict[str, Any]:
        return research_image_ingest.process(
            img_store,
            source="wechat-mp",
            seconds=30,
            max_images=48,
            max_jobs=max_jobs,
            max_discoveries=max_discoveries,
            usage_date=usage_date,
        )

    res = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-07",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=True,
        drain_images=True,
        image_drainer=real_drainer,
    )
    assert res["ok"] is True
    assert res["captured_new"] == 2
    assert all(call.get("include_image_urls") is True for call in get_doc_calls)

    # Pre-discovered job completed with 0 detail reads and 0 discovery quota consumed
    assert discover_stub.call_count == 0
    assert download_stub.call_count == 1
    assert download_stub.call_args[0][0] == img_url
    assert res["image_drain"]["discovery_reads"] == 0
    assert res["image_drain"]["indexed"] == 1
    assert store.get_daily_usage("2026-12-07")["image_discover"] == sync_mod.DEFAULT_MAX_DAILY_IMAGE_DISCOVERS

    # Inspect queue files:
    # - doc_with_img (non-empty image_urls) got 'items' and completed without discover()
    # - doc_no_img (empty image_urls=[]) did NOT write 'items' so attachment discovery stays available
    # - legacy_no_items stayed untouched because discovery quota was already 10/10
    by_key = {
        json.loads(qf.read_text(encoding="utf-8"))["doc_key"]: json.loads(qf.read_text(encoding="utf-8"))
        for qf in (tmp_path / "state" / "research-images" / "queue").glob("*.json")
    }
    assert by_key["alphaengine:doc_with_img"]["status"] == "complete"
    assert len(by_key["alphaengine:doc_with_img"]["items"]) == 1
    assert by_key["alphaengine:doc_with_img"]["items"][0]["src"] == img_url
    assert by_key["alphaengine:doc_no_img"]["status"] == "queued"
    assert "items" not in by_key["alphaengine:doc_no_img"]
    assert by_key["alphaengine:legacy_no_items"]["status"] == "queued"
    assert by_key["alphaengine:legacy_no_items"]["attempts"] == 0
    assert "items" not in by_key["alphaengine:legacy_no_items"]


def test_post_hoc_discovery_ledger_lock_contention_and_search_quota_independence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    scripts_dir = str(CODE_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_image_ingest
    import research_images

    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )

    def search_quota_mcp(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            raise sync_mod.AlphaEngineError("E_QUOTA_EXCEEDED: search quota reached")
        raise AssertionError(name)

    store = store_mod.Store(root=tmp_path / "case", code_root=CODE_ROOT)
    store.ensure_schema()
    for k in ("legacy_1", "legacy_2", "legacy_3"):
        research_images.enqueue(
            "wechat-mp",
            f"alphaengine:{k}",
            "tmtb",
            {"doc_id": k},
            {"title": k, "date": "2026-12-01"},
            root=store.root,
        )

    img_store = research_images.ImageStore(root=store.root, code_root=CODE_ROOT)
    discover_stub = create_autospec(research_image_ingest.discover, return_value=[])
    monkeypatch.setattr(research_image_ingest, "discover", discover_stub)

    def real_drainer(
        max_jobs: int,
        *,
        max_discoveries: int | None = None,
        usage_date: str | None = None,
    ) -> dict[str, Any]:
        return research_image_ingest.process(
            img_store,
            source="wechat-mp",
            seconds=30,
            max_images=48,
            max_jobs=max_jobs,
            max_discoveries=max_discoveries,
            usage_date=usage_date,
        )

    # 1. Worker lock held -> 0 discoveries performed, 0 deducted from daily ledger!
    img_store.home.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (img_store.home / "worker.lock").open("w") as held_lock:
        fcntl.flock(held_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            r_locked = sync_mod.run_sync(
                store=store,
                accounts_path=acc_file,
                today="2026-12-07",
                mcp_fn=search_quota_mcp,
                embed_fn=_fake_embed,
                drain_images=True,
                image_drainer=real_drainer,
            )
        finally:
            fcntl.flock(held_lock, fcntl.LOCK_UN)

    assert r_locked["quota_hit"] is True
    assert r_locked["image_drain"]["status"] == "pending"
    assert r_locked["image_drain"]["discovery_reads"] == 0
    assert discover_stub.call_count == 0
    assert store.get_daily_usage("2026-12-07")["image_discover"] == 0

    # 2. After lock releases, search_library E_QUOTA_EXCEEDED does NOT block image discovery:
    #    all 3 legacy jobs run and exactly 3 discoveries are written to the daily ledger.
    r_after = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-07",
        mcp_fn=search_quota_mcp,
        embed_fn=_fake_embed,
        drain_images=True,
        image_drainer=real_drainer,
    )
    assert r_after["quota_hit"] is True
    assert discover_stub.call_count == 3
    assert r_after["image_drain"]["discovery_reads"] == 3
    assert store.get_daily_usage("2026-12-07")["image_discover"] == 3


def test_backfill_preserves_image_discovery_quota_for_same_day_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import Image

    scripts_dir = str(CODE_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_image_ingest
    import research_images

    assert sync_mod.DEFAULT_MAX_DAILY_IMAGE_DISCOVERS == 10
    assert sync_mod.DEFAULT_BACKFILL_MAX_DAILY_IMAGE_DISCOVERS == 0

    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )
    store.ensure_schema()

    # Seed 12 undiscovered legacy image jobs (more than daily cap 10)
    for idx in range(12):
        research_images.enqueue(
            "wechat-mp",
            f"alphaengine:legacy_{idx:02d}",
            "tmtb",
            {"doc_id": f"legacy_{idx:02d}"},
            {"title": f"Legacy {idx}", "date": "2026-11-20"},
            root=tmp_path,
        )

    bf_img_url = "https://mmbiz.qpic.cn/backfill_predisc.png?wx_fmt=png"

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            d_from, d_to = args["date_from"], args["date_to"]
            if d_from <= "2026-11-05" <= d_to:
                return {
                    "results": [
                        {
                            "doc_id": "bf_predisc",
                            "title": "补库含图篇",
                            "publish_time": "2026-11-05 09:00:00",
                            "institution_id": ["INST_A"],
                        },
                        {
                            "doc_id": "bf_extra",
                            "title": "补库待续篇",
                            "publish_time": "2026-11-06 09:00:00",
                            "institution_id": ["INST_A"],
                        },
                    ],
                    "has_more": False,
                    "cursor": None,
                }
            return {"results": [], "has_more": False, "cursor": None}
        if name == "get_document":
            if args["doc_id"] == "bf_predisc":
                return {
                    "text": "补库含图正文",
                    "next_offset": None,
                    "complete": True,
                    "metadata": {},
                    "image_urls": [bf_img_url],
                }
            return {"text": "普通正文", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    png_buf = io.BytesIO()
    Image.new("RGB", (200, 160), color=(30, 120, 210)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    discover_stub = create_autospec(research_image_ingest.discover, return_value=[])
    download_stub = create_autospec(research_image_ingest.download_image, return_value=png_bytes)
    monkeypatch.setattr(research_image_ingest, "discover", discover_stub)
    monkeypatch.setattr(research_image_ingest, "download_image", download_stub)

    _enable_real_wechat_mp_plugin(monkeypatch, tmp_path)
    img_store = research_images.ImageStore(root=tmp_path, code_root=CODE_ROOT)
    img_store.embed = create_autospec(img_store.embed, return_value=np.ones(research_images.DIMS, dtype=np.float32))
    assert "wechat-mp" in research_images.allowed_sources(CODE_ROOT)

    def real_drainer(
        max_jobs: int,
        *,
        max_discoveries: int | None = None,
        usage_date: str | None = None,
    ) -> dict[str, Any]:
        return research_image_ingest.process(
            img_store,
            source="wechat-mp",
            seconds=sync_mod.DEFAULT_IMAGE_DRAIN_SECONDS,
            max_images=sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES,
            max_jobs=max_jobs,
            max_discoveries=max_discoveries,
            usage_date=usage_date,
        )

    # 1. Nightly backfill runs first on 2026-12-11 (02:30 Shanghai):
    #    drains pre-discovered image WITHOUT consuming any daily image_discover quota!
    rb = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        since="2026-11-01",
        today="2026-12-11",
        max_reads=1,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=True,
        drain_images=True,
        image_drainer=real_drainer,
    )
    assert rb["ok"] is True
    assert rb["status"] == "in_progress"
    assert rb["captured_new"] == 1
    assert rb["image_reads_used"] == 0
    assert rb["image_drain"]["indexed"] == 1
    assert rb["image_drain"]["discovery_reads"] == 0
    assert discover_stub.call_count == 0
    assert download_stub.call_count == 1
    assert store.get_daily_usage("2026-12-11")["image_discover"] == 0

    # 2. Finish backfill and run the already_completed backfill path on the SAME day:
    #    neither active-completion nor already_completed backfill consumes image_discover quota.
    rb_finish = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        since="2026-11-01",
        today="2026-12-11",
        max_reads=10,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=True,
        drain_images=True,
        image_drainer=real_drainer,
    )
    assert rb_finish["status"] == "completed"
    assert rb_finish["image_reads_used"] == 0
    assert discover_stub.call_count == 0

    rb_done = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        since="2026-11-01",
        today="2026-12-11",
        max_reads=10,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=True,
        drain_images=True,
        image_drainer=real_drainer,
    )
    assert rb_done["status"] == "already_completed"
    assert rb_done["image_reads_used"] == 0
    assert discover_stub.call_count == 0
    assert store.get_daily_usage("2026-12-11")["image_discover"] == 0

    # 3. Same-day incremental sync runs later (07:00 Shanghai):
    #    gets the full DEFAULT_MAX_DAILY_IMAGE_DISCOVERS (10) quota for legacy image discovery.
    rs = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-11",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=True,
        drain_images=True,
        image_drainer=real_drainer,
    )
    assert rs["ok"] is True
    assert discover_stub.call_count == sync_mod.DEFAULT_MAX_DAILY_IMAGE_DISCOVERS
    assert rs["image_drain"]["discovery_reads"] == sync_mod.DEFAULT_MAX_DAILY_IMAGE_DISCOVERS
    assert store.get_daily_usage("2026-12-11")["image_discover"] == sync_mod.DEFAULT_MAX_DAILY_IMAGE_DISCOVERS


def test_default_image_drain_uses_raised_per_round_limit_and_processes_over_48(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PIL import Image

    scripts_dir = str(CODE_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_image_ingest
    import research_images

    assert sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES == 200
    assert sync_mod.DEFAULT_IMAGE_DRAIN_SECONDS == 360
    assert 1 <= sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES <= 500
    assert 1 <= sync_mod.DEFAULT_IMAGE_DRAIN_SECONDS <= 600

    store = store_mod.Store(root=tmp_path / "wired", code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "本分阿卓", "institution_id": "INST_A", "enabled": True}],
    )
    store.ensure_schema()

    img_url = "https://mmbiz.qpic.cn/sample_wired.png?wx_fmt=png"
    research_images.enqueue(
        "wechat-mp",
        "alphaengine:wired_predisc",
        "tmtb",
        {"doc_id": "wired_predisc"},
        {"title": "Wired", "date": "2026-12-11"},
        root=store.root,
        items=[{"kind": "url", "src": img_url, "name": "", "locator": f"html:{research_images.sha(img_url.encode())}"}],
    )

    drain_stub = create_autospec(
        research_images.drain,
        return_value={"ok": True, "status": "ok", "indexed": 1, "discovery_reads": 0},
    )
    monkeypatch.setattr(research_images, "drain", drain_stub)

    def empty_mcp(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        return {"results": [], "has_more": False, "cursor": None}

    # Verify default production path (image_drainer=None) passes raised max_images & seconds to research_images.drain
    rs = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-11",
        mcp_fn=empty_mcp,
        embed_fn=_fake_embed,
        drain_images=True,
    )
    assert rs["ok"] is True
    assert drain_stub.call_count == 1
    assert drain_stub.call_args.kwargs["max_images"] == sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES
    assert drain_stub.call_args.kwargs["seconds"] == sync_mod.DEFAULT_IMAGE_DRAIN_SECONDS
    assert rs["image_drain"]["max_images"] == sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES

    rb = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        since="2026-12-01",
        today="2026-12-11",
        mcp_fn=empty_mcp,
        embed_fn=_fake_embed,
        drain_images=True,
    )
    assert rb["ok"] is True
    assert drain_stub.call_count == 2
    assert drain_stub.call_args.kwargs["max_images"] == sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES
    assert drain_stub.call_args.kwargs["seconds"] == sync_mod.DEFAULT_IMAGE_DRAIN_SECONDS
    assert drain_stub.call_args.kwargs["max_discoveries"] == 0
    assert rb["image_drain"]["max_images"] == sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES

    # Verify the worker processes > 48 pre-discovered images in one round under the raised constant
    batch_root = tmp_path / "batch60"
    _enable_real_wechat_mp_plugin(monkeypatch, batch_root)
    img_store = research_images.ImageStore(root=batch_root, code_root=CODE_ROOT)
    img_store.embed = create_autospec(img_store.embed, return_value=np.ones(research_images.DIMS, dtype=np.float32))
    assert "wechat-mp" in research_images.allowed_sources(CODE_ROOT)

    items_60 = [
        {
            "kind": "url",
            "src": f"https://mmbiz.qpic.cn/batch_{i:03d}.png",
            "name": "",
            "locator": f"html:{research_images.sha(f'batch_{i:03d}'.encode())}",
        }
        for i in range(60)
    ]
    research_images.enqueue(
        "wechat-mp",
        "alphaengine:batch_60_doc",
        "tmtb",
        {"doc_id": "batch_60_doc"},
        {"title": "Batch 60", "date": "2026-12-11"},
        root=batch_root,
        items=items_60,
    )

    png_buf = io.BytesIO()
    Image.new("RGB", (180, 140), color=(40, 150, 90)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    download_stub = create_autospec(research_image_ingest.download_image, return_value=png_bytes)
    monkeypatch.setattr(research_image_ingest, "download_image", download_stub)

    res = research_image_ingest.process(
        img_store,
        source="wechat-mp",
        seconds=sync_mod.DEFAULT_IMAGE_DRAIN_SECONDS,
        max_images=sync_mod.DEFAULT_IMAGE_DRAIN_MAX_IMAGES,
        max_jobs=10,
        max_discoveries=0,
        usage_date="2026-12-11",
    )
    assert res["ok"] is True
    assert res["indexed"] == 60
    assert res["pending_jobs"] == 0
    assert download_stub.call_count == 60
