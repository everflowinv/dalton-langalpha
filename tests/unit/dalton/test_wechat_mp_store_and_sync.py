"""Unit tests for dalton-wechat-mp store, batched sync, backfill, alerts, and image enqueueing."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import numpy as np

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
    assert len(accounts) == 12
    known = {a["name"]: a["institution_id"] for a in accounts if a["institution_id"]}
    unresolved = [a["name"] for a in accounts if a["institution_id"] is None]
    assert len(known) == 11
    assert known["180K"] == "INST_7DE35A1B"
    assert known["本分阿卓"] == "INST_SOCIAL_E125F9FA"
    assert known["午夜巴黎 v"] == "INST_SOCIAL_C3B9A8B9"
    assert unresolved == ["范德依彪"]

    runtime_cfg = tmp_path / "host-cfg" / "wechat-mp-accounts.json"
    assert not runtime_cfg.exists()
    loaded_path, loaded_cfg = sync_mod.load_accounts_config(runtime_cfg)
    assert loaded_path == runtime_cfg.resolve()
    assert runtime_cfg.is_file()
    assert len(loaded_cfg["accounts"]) == 12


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
