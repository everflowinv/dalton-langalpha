"""Unit tests for dalton-wechat-mp store, batched sync, backfill, alerts, and image enqueueing."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from typing import Any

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
        "lookback_days": 7,
        "overlap_days": 2,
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
                            # Older than batch window (today=2026-12-02, lookback=7 -> 2026-11-25) -> stops pagination
                            "doc_id": "doc_too_old",
                            "title": "太旧文章",
                            "publish_time": "2026-11-20 10:00:00",
                            "institution_id": ["INST_A"],
                            "institution_name": ["本分阿卓"],
                        },
                    ],
                    "has_more": True,
                    "cursor": "page_3_should_not_fetch",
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
            day = f"2026-11-{19 + j:02d}"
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

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            d_from = args["date_from"]
            d_to = args["date_to"]
            filtered = [it for it in all_items if d_from <= it["publish_time"][:10] <= d_to]
            offset = int(args.get("cursor") or 0)
            page = filtered[offset : offset + args["limit"]]
            has_more = offset + len(page) < len(filtered)
            return {"results": page, "has_more": has_more, "cursor": offset + len(page) if has_more else None}
        if name == "get_document":
            return {"text": f"Unique body for {args['doc_id']}", "next_offset": None, "complete": True, "metadata": {}}
        raise AssertionError(name)

    # Day 1: capped at 40 total, max 10 per account
    res1 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        date_from="2026-11-18",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert res1["reads_used"] == 40
    assert res1["deferred_count"] == 20
    assert all(cnt <= 10 for cnt in res1["reads_by_account"].values())
    # Accounts with deferred items must NOT advance last_covered_date to 2026-12-02
    states = store.get_sync_states()
    assert any((st["last_covered_date"] or "") < "2026-12-02" for st in states.values())

    # Day 2: automatically catches up remaining 20 articles
    res2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-03",
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
    )
    assert res2["reads_used"] == 20
    assert res2["deferred_count"] == 0
    assert store.status()["documents"] == 60
    assert all(st["last_covered_date"] == "2026-12-03" for st in store.get_sync_states().values())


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


def test_pagination_empty_page_max_pages_and_non_sliding_first_run(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [
            {"name": "AccA", "institution_id": "INST_A", "enabled": True},
            {"name": "AccB", "institution_id": "INST_B", "enabled": True},
        ],
    )

    # 1. Empty page with has_more=True continues to cursor page; hitting max_pages sets exhausted=False
    calls: list[Any] = []

    def paged_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
            calls.append(args.get("cursor"))
            if args.get("cursor") is None:
                return {"results": [], "has_more": True, "cursor": "p2"}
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
    # Neither account advances last_covered_date when list is not exhausted; first-run start preserved
    states = store.get_sync_states()
    assert states["INST_A"]["last_covered_date"] is None
    assert states["INST_A"]["query_start_date"] == "2026-11-25"
    assert states["INST_B"]["last_covered_date"] is None
    assert states["INST_B"]["query_start_date"] == "2026-11-25"

    # 2. Next day (2026-12-03): query start must NOT slide to 2026-11-26; it resumes from 2026-11-25
    # Also test first-run deferral when another account consumes total cap
    store2 = store_mod.Store(root=tmp_path / "s2", code_root=CODE_ROOT)
    seen_windows: list[tuple[str, str]] = []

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
    st_b = store2.get_sync_states()["INST_B"]
    assert st_b["last_covered_date"] == "2026-11-24"
    assert st_b["query_start_date"] == "2026-11-25"

    # Next day 2026-12-03: default 7-day window would have been 2026-11-26, but saved progress catches 2026-11-25!
    r2 = sync_mod.run_sync(
        store=store2,
        accounts_path=acc_file,
        today="2026-12-03",
        max_total=10,
        mcp_fn=cap_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert seen_windows[1][0] <= "2026-11-25"
    assert r2["captured_new"] == 1
    assert store2.status()["documents"] == 2
    assert store2.get_sync_states()["INST_B"]["last_covered_date"] == "2026-12-03"


def test_backfill_oldest_first_per_account_completion_and_max_reads_clamp(tmp_path: Path) -> None:
    store = store_mod.Store(root=tmp_path, code_root=CODE_ROOT)
    acc_file = _write_accounts(
        tmp_path / "accounts.json",
        [{"name": "AccA", "institution_id": "INST_A", "enabled": True}],
    )
    # Out-of-order rank_date: Oct 1 ranked before Nov 1
    catalog = [
        {"doc_id": "a_oct", "title": "Oct", "publish_time": "2026-10-01 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "a_nov", "title": "Nov", "publish_time": "2026-11-01 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "a_sep", "title": "Sep", "publish_time": "2026-09-01 09:00:00", "institution_id": ["INST_A"]},
        {"doc_id": "b_aug", "title": "B Aug", "publish_time": "2026-08-15 09:00:00", "institution_id": ["INST_B"]},
    ]
    fetched_order: list[str] = []

    def fake_mcp(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "auth_status":
            return {"status": "ready"}
        if name == "search_library":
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

    # Run 1 with max_reads=2 reads oldest two (Sep, Oct), leaves Nov for Run 2 (even on next calendar day!)
    r1 = sync_mod.run_backfill(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        max_reads=2,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        enqueue_images=False,
    )
    assert fetched_order == ["a_sep", "a_oct"]
    assert r1["status"] == "in_progress"
    assert r1["backfill_state"]["accounts"]["INST_A"]["cursor_date_from"] == "2026-11-01"

    # Run 2 on next day (2026-12-03) keeps checkpoint and reads Nov, completing INST_A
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
    assert fetched_order == ["a_sep", "a_oct", "a_nov"]
    assert r2["status"] == "completed"
    assert r2["backfill_state"]["accounts"]["INST_A"]["status"] == "completed"

    # Now add newly resolved INST_B -> backfill resumes for INST_B only!
    _write_accounts(
        acc_file,
        [
            {"name": "AccA", "institution_id": "INST_A", "enabled": True},
            {"name": "AccB", "institution_id": "INST_B", "enabled": True},
        ],
    )
    fetched_order.clear()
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
    assert r3["backfill_state"]["accounts"]["INST_B"]["status"] == "completed"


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

    extra_plugins_dir = CODE_ROOT / "extra_plugins"
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_plugins_dir))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(CODE_ROOT))
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("APP_ENV", "everflow")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", raising=False)

    # 1. Plugin declares image_source without research_connector
    assert "wechat-mp" in extra_image_source_ids()
    assert all(spec.plugin_name != "dalton-wechat-mp" for spec in extra_research_connector_specs())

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


def test_image_enqueue_retry_backlog_drain_and_quota_accounting(tmp_path: Path) -> None:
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

    # 2. Run 2 has 0 new articles, idempotently retries pending enqueue, drains backlog, and counts discovery read
    drain_calls = 0

    def fake_drainer() -> dict[str, Any]:
        nonlocal drain_calls
        drain_calls += 1
        # Simulate worker discovering items on every pending queue job
        for qf in (tmp_path / "state" / "research-images" / "queue").glob("*.json"):
            job = json.loads(qf.read_text(encoding="utf-8"))
            job["items"] = []
            job["attempts"] = job.get("attempts", 0) + 1
            job["status"] = "complete"
            qf.write_text(json.dumps(job), encoding="utf-8")
        return {"ok": True, "status": "ok", "indexed": 0, "pending_jobs": 0}

    r2 = sync_mod.run_sync(
        store=store,
        accounts_path=acc_file,
        today="2026-12-02",
        max_total=40,
        mcp_fn=fake_mcp,
        embed_fn=_fake_embed,
        drain_images=True,
        image_drainer=fake_drainer,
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
    assert r1["account_errors"]["INST_Z"] == ["ae_leak: E_MCP_TOOL_ERROR"]
    assert r2["account_errors"]["INST_Z"] == ["ae_leak: E_MCP_TOOL_ERROR"]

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

    # 2. Mid-read disconnect / auth expiry immediately alerts, stops loop, and preserves unread progress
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
    assert fetched == ["d1", "d2"]  # stopped immediately without trying d3
    assert rd["deferred_count"] == 2  # d2 and d3 preserved as unread
    assert len(alerts) == 1
    assert "LEAK_ME_NOT" not in (alerts[0].get("detail") or "")
    assert store3.status()["indexed_documents"] == 1  # d1 was still embedded
    assert store3.get_sync_states()["INST_Z"]["last_covered_date"] == "2026-12-01"
