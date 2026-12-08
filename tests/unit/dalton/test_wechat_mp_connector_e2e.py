"""End-to-end tests for the `dalton-wechat-mp` read-only research-host connector plugin."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from src.dalton.capabilities import (
    capabilities_fingerprint,
    effective_capabilities,
    extra_data_map_specs,
    extra_research_connector_specs,
    extra_trusted_provenance_servers,
    is_bundled_plugin_enabled_by_capability,
    is_mcp_server_enabled_by_capability,
    is_research_source_enabled,
)
from src.dalton.content_assembly import decide_topic_research_internal_memory
from src.dalton.data_map import builder as data_map_builder
from src.dalton.data_map import health as data_map_health
from src.dalton.plugin_loader import load_extra_plugin_dalton_specs
from src.dalton.profile import DeploymentProfile
from src.dalton.provenance.declared_sources import expand_declared_sources
from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime, create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
CODE_ROOT = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
EXTRA_PLUGINS_DIR = CODE_ROOT / "extra_plugins"
PLUGIN_DIR = EXTRA_PLUGINS_DIR / "dalton-wechat-mp"
DIMS = 3072


def _load_plugin_module(mod_name: str, filename: str) -> Any:
    path = PLUGIN_DIR / filename
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _basis_vec(axis: int) -> list[float]:
    arr = np.zeros(DIMS, dtype=np.float32)
    arr[axis % DIMS] = 1.0
    return arr.tolist()


def _reset_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_ENABLED",
        "DALTON_EXTRA_PLUGINS_DIR",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_BATCH4_CONNECTORS_ENABLED",
        "DALTON_BRIDGE_MCP_MODE",
        "DALTON_PLUGIN_WECHAT_MP_ENABLED",
        "DALTON_EMBEDDING_MODEL",
        "DALTON_RESEARCH_CODE",
        "DALTON_RESEARCH_HOST_ENV_FILE",
        "DALTON_REPO_ENV_FILE",
        "GEMINI_API_KEY",
        "LANGALPHA_CONFIG_FILE",
        "PTC_CONFIG_FILE",
    ):
        monkeypatch.delenv(key, raising=False)


def _seed_wechat_mp_db(data_root: Path) -> None:
    store_mod = _load_plugin_module("test_wxmp_e2e_store", "store.py")
    store = store_mod.Store(root=data_root, code_root=CODE_ROOT)

    # Doc 1: indexed, axis 1 (keyword + semantic target)
    body_1 = (
        "算力基础设施拆解：GB200 NVL72 液冷机柜出货节奏加快，光模块 1.6T 需求上修。"
        "头部云厂商资本开支指引强于预期，铜缆背板与液冷分配单元成为核心增量。"
    )
    cap_1 = store.capture(
        ae_doc_id="90001001",
        institution_id="INST_SOCIAL_E125F9FA",
        account_name="本分阿卓",
        title="GB200 液冷与光模块产业链深度拆解",
        body=body_1,
        publish_date="2026-12-01",
        published_at="2026-12-01T08:00:00+08:00",
        source_url="https://mp.weixin.qq.com/s/doc90001001",
        raw_payload={"doc_id": "90001001", "title": "GB200 液冷与光模块产业链深度拆解", "body": body_1},
        enqueue_images=False,
    )
    assert cap_1["raw_path"] and (data_root / cap_1["raw_path"]).is_file()

    # Doc 2: indexed, axis 2 (semantic-only target for hybrid RRF verification — does NOT contain keyword '液冷')
    body_2 = (
        "买方随笔：先进封装 CoWoS 产能与 HBM4 堆叠良率进入爬坡期，"
        "台积电后端设备订单能见度延伸至明年下半年，关注晶圆级测试环节。"
    )
    store.capture(
        ae_doc_id="90001002",
        institution_id="INST_SOCIAL_69B8255A",
        account_name="梓豪谈芯",
        title="先进封装与 HBM4 良率跟踪随笔",
        body=body_2,
        publish_date="2026-11-30",
        published_at="2026-11-30T10:30:00+08:00",
        source_url="https://mp.weixin.qq.com/s/doc90001002",
        enqueue_images=False,
    )

    # Doc 3: body-duplicate of Doc 1 -> creates alias alphaengine:90001001_dup -> doc 1
    dup_res = store.capture(
        ae_doc_id="90001001_dup",
        institution_id="INST_SOCIAL_07E02F40",
        account_name="404K",
        title="转载：GB200 液冷拆解",
        body=body_1,
        publish_date="2026-12-01",
        published_at="2026-12-01T09:00:00+08:00",
        enqueue_images=False,
    )
    assert dup_res["reused"] is True
    assert dup_res["dedup_reason"] == "body_sha256"

    # Embed Doc 1 (axis 1) and Doc 2 (axis 2)
    def _fake_embed(texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for t in texts:
            if "GB200" in t:
                out.append(_basis_vec(1))
            else:
                out.append(_basis_vec(2))
        return out

    idx_res = store.index_pending(embed=_fake_embed)
    assert idx_res["ok"] is True
    assert idx_res["indexed_this_run"] == 2

    # Doc 4: left in pending_embed (must remain keyword-searchable & listable)
    store.capture(
        ae_doc_id="90001004",
        institution_id="INST_SOCIAL_07E02F40",
        account_name="404K",
        title="国产算力与液冷机柜招标跟踪",
        body="最新液冷机柜招标显示单瓦散热成本下降，国产服务器厂商份额提升。",
        publish_date="2026-11-28",
        published_at="2026-11-28T15:00:00+08:00",
        enqueue_images=False,
    )

    # Doc 5: inaccessible sentinel row (must never leak into search/list/read)
    store.mark_no_access(
        ae_doc_id="90001099",
        institution_id="INST_SOCIAL_07E02F40",
        account_name="404K",
        title="不可读文章",
        publish_date="2026-12-02",
    )


async def _mcp_call(
    client: httpx.AsyncClient,
    path: str,
    headers: dict[str, str],
    name: str,
    arguments: dict[str, Any],
    rpc_id: int = 1,
) -> tuple[int, dict[str, Any]]:
    resp = await client.post(
        path,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    body = resp.json()
    text = body["result"]["content"][0]["text"]
    return resp.status_code, json.loads(text)


def test_plugin_manifest_and_mcp_config_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_env(monkeypatch)
    manifest = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
    mcp_cfg = json.loads((PLUGIN_DIR / "mcp.json").read_text(encoding="utf-8"))

    assert manifest["name"] == "dalton-wechat-mp"
    lang_srv = manifest["extensions"]["ai.langalpha"]["servers"]["dalton_wechat_mp"]
    assert lang_srv["tool_exposure_mode"] == "summary"
    assert "wxmp:" in lang_srv["description"]
    assert "alphaengine:" in lang_srv["instruction"]

    dalton_ext = manifest["extensions"]["ai.dalton"]
    assert dalton_ext["connector_tier"] == "research_host"
    assert dalton_ext["trusted_provenance_servers"] == ["dalton_wechat_mp"]
    assert dalton_ext["research_connector"]["route_id"] == "wechat-mp"
    assert dalton_ext["research_connector"]["server_name"] == "dalton_wechat_mp"
    assert dalton_ext["research_connector"]["prefixes"] == ["wxmp"]
    assert dalton_ext["research_connector"]["probe_operation"] == "list"
    assert dalton_ext["data_map"]["title"] == "公众号文章库"
    assert (
        dalton_ext["data_map"]["description"]
        == "已配置投研公众号每日归档全文与向量检索，查产业拆解与买方随笔"
    )
    assert dalton_ext["data_map"]["include_in_all"] is True

    srv_entry = mcp_cfg["mcpServers"]["dalton_wechat_mp"]
    assert srv_entry["type"] == "streamable-http"
    assert srv_entry["url"] == "${DALTON_RESEARCH_HOST_URL}/mcp/wechat-mp"
    assert srv_entry["headers"]["Authorization"] == "Bearer ${DALTON_RESEARCH_HOST_TOKEN}"


def test_wechat_mp_connector_http_federated_sources_datamap_and_health_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    # Ensure GEMINI_API_KEY is unset for initial fallback check
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    data_root = tmp_path / "research_home"
    _seed_wechat_mp_db(data_root)

    cfg = ResearchHostConfig(
        data_root=data_root,
        code_root=CODE_ROOT,
        mcp_token="test-mcp-token",
        admin_token="test-admin-token",
        profile=DeploymentProfile.EVERFLOW,
    )
    rt = ResearchHostRuntime(cfg)
    assert "wechat-mp" in rt.loaded_extra_plugin_connectors
    assert "wechat-mp" in rt.registry.connectors
    app = create_app(runtime=rt)
    from src.dalton.sandbox_caller_identity import sign_caller_token

    int_tok = sign_caller_token({"user": "wechat-test-int", "tier": "internal"}, admin_token=cfg.admin_token)
    assert int_tok is not None
    headers = {
        "Authorization": "Bearer test-mcp-token",
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": int_tok,
    }

    async def _exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            # 1. /healthz reports ok; /admin/health reports wechat-mp enabled
            h_resp = await client.get("/healthz")
            assert h_resp.status_code == 200
            assert h_resp.json()["ok"] is True
            adm_resp = await client.get("/admin/health", headers={"Authorization": f"Bearer {cfg.admin_token}"})
            assert adm_resp.status_code == 200
            assert adm_resp.json()["connectors"]["wechat-mp"] is True

            # 2. /mcp/wechat-mp tools/list
            tl_resp = await client.post(
                "/mcp/wechat-mp",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            assert tl_resp.status_code == 200
            tool_names = [t["name"] for t in tl_resp.json()["result"]["tools"]]
            assert set(tool_names) == {"search", "read", "list"}

            # 3. /mcp/wechat-mp list (ordered by publish_date DESC, excludes no_access row 2026-12-02)
            code, list_res = await _mcp_call(client, "/mcp/wechat-mp", headers, "list", {"limit": 10}, 2)
            assert code == 200
            assert list_res["ok"] is True
            assert list_res["status"] == "ok"
            assert [r["document_id"] for r in list_res["results"]] == [
                "wxmp:90001001",
                "wxmp:90001002",
                "wxmp:90001004",
            ]
            assert list_res["results"][0]["publish_date"] == "2026-12-01"
            assert list_res["results"][0]["url"] == "https://mp.weixin.qq.com/s/doc90001001"
            assert "location" not in list_res["results"][0]
            assert "raw_path" not in list_res["results"][0]
            assert "originals/" not in json.dumps(list_res, ensure_ascii=False)
            assert list_res["_sources"][0]["identifier"] == "alphaengine:90001001"
            assert list_res["_sources"][0]["document_id"] == "wxmp:90001001"
            assert list_res["_sources"][0]["publisher"] == "本分阿卓"
            assert list_res["_sources"][0]["private"] is True

            # 4. /mcp/wechat-mp search without GEMINI_API_KEY -> keyword fallback + warning
            code, kw_res = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "search",
                {"query": "液冷", "limit": 10},
                3,
            )
            assert code == 200
            assert kw_res["ok"] is True
            assert kw_res["status"] == "partial"
            assert any("GEMINI_API_KEY" in w and "关键词" in w for w in kw_res["warnings"])
            hit_ids = [r["document_id"] for r in kw_res["results"]]
            assert hit_ids == ["wxmp:90001001", "wxmp:90001004"]
            assert "location" not in kw_res["results"][0]
            assert "raw_path" not in kw_res["results"][0]
            assert "originals/" not in json.dumps(kw_res, ensure_ascii=False)
            src0 = kw_res["_sources"][0]
            assert src0["identifier"] == "alphaengine:90001001"
            assert src0["document_id"] == "wxmp:90001001"
            assert src0["publisher"] == "本分阿卓"
            assert src0["identity"] == "news"
            assert src0["private"] is True

            # 4b. params.sender filter + start/end date filter
            code, sender_res = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "search",
                {"query": "液冷", "params": {"sender": "本分阿卓", "search_mode": "keyword"}},
                4,
            )
            assert code == 200
            assert sender_res["ok"] is True
            assert sender_res["status"] == "ok"
            assert sender_res["warnings"] == []
            assert [r["document_id"] for r in sender_res["results"]] == ["wxmp:90001001"]

            code, date_res = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "search",
                {
                    "query": "液冷",
                    "start": "2026-11-28",
                    "end": "2026-11-29",
                    "params": {"search_mode": "keyword"},
                },
                5,
            )
            assert code == 200
            assert [r["document_id"] for r in date_res["results"]] == ["wxmp:90001004"]

            # 5. Hybrid RRF search via real google.genai SDK path:
            #    ignores global DALTON_EMBEDDING_MODEL and sends connector's fixed API_MODEL / DIMS
            from types import SimpleNamespace
            from google import genai

            sdk_calls: list[dict[str, Any]] = []

            class _FakeModels:
                def embed_content(self, *, model: str, contents: Any, config: Any = None) -> Any:
                    sdk_calls.append({"model": model, "contents": contents, "config": dict(config or {})})
                    return SimpleNamespace(embeddings=[SimpleNamespace(values=_basis_vec(2))])

            class _FakeClient:
                def __init__(self, *, api_key: str, http_options: Any = None) -> None:
                    self.api_key = api_key
                    self.http_options = http_options
                    self.models = _FakeModels()

            monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
            monkeypatch.setenv("DALTON_EMBEDDING_MODEL", "gemini-embedding-2-preview")
            monkeypatch.setattr(genai, "Client", _FakeClient)
            try:
                code, hybrid_res = await _mcp_call(
                    client,
                    "/mcp/wechat-mp",
                    headers,
                    "search",
                    {"query": "液冷", "limit": 5},
                    6,
                )
            finally:
                monkeypatch.delenv("GEMINI_API_KEY", raising=False)
                monkeypatch.delenv("DALTON_EMBEDDING_MODEL", raising=False)
            assert code == 200
            assert hybrid_res["ok"] is True
            assert len(sdk_calls) == 1
            assert sdk_calls[0]["model"] == "gemini-embedding-2"
            assert sdk_calls[0]["config"] == {
                "task_type": "RETRIEVAL_QUERY",
                "output_dimensionality": DIMS,
            }
            hybrid_ids = [r["document_id"] for r in hybrid_res["results"]]
            # Doc 2 has cosine=1.0 on axis 2 (semantic rank #1); Doc 1 has keyword rank #1
            assert "wxmp:90001002" in hybrid_ids
            assert "wxmp:90001001" in hybrid_ids
            # Pending doc triggers partial-embedding warning while remaining searchable
            assert any("向量化" in w for w in hybrid_res["warnings"])

            # 6. /mcp/wechat-mp read with pagination + alias read + inaccessible doc rejection
            code, read_p1 = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "read",
                {"document": "wxmp:90001001", "params": {"offset": 0, "max_chars": 20}},
                7,
            )
            assert code == 200
            assert read_p1["ok"] is True
            assert read_p1["document"]["document_id"] == "wxmp:90001001"
            assert read_p1["document"]["canonical_id"] == "alphaengine:90001001"
            assert read_p1["document"]["url"] == "https://mp.weixin.qq.com/s/doc90001001"
            assert "location" not in read_p1["document"]
            assert "raw_path" not in read_p1["document"]
            assert "originals/" not in json.dumps(read_p1, ensure_ascii=False)
            assert len(read_p1["document"]["content"]) == 20
            assert read_p1["document"]["truncated"] is True
            assert read_p1["document"]["next_offset"] == 20
            assert read_p1["_sources"][0]["identifier"] == "alphaengine:90001001"
            assert read_p1["_sources"][0]["publisher"] == "本分阿卓"
            assert read_p1["_sources"][0]["private"] is True

            code, read_p2 = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "get_document",
                {"document": "wxmp:90001001", "params": {"offset": 20, "max_chars": 500}},
                8,
            )
            assert code == 200
            assert read_p2["ok"] is True
            assert read_p2["document"]["truncated"] is False
            assert read_p2["document"]["next_offset"] is None
            assert (read_p1["document"]["content"] + read_p2["document"]["content"]).startswith(
                "算力基础设施拆解：GB200 NVL72"
            )

            # Body-deduped alias resolves to canonical Doc 1 body, while declaring requested upstream ID
            code, alias_read = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "read",
                {"document": "wxmp:90001001_dup"},
                9,
            )
            assert code == 200
            assert alias_read["ok"] is True
            assert alias_read["document"]["document_id"] == "wxmp:90001001"
            assert alias_read["_sources"][0]["identifier"] == "alphaengine:90001001_dup"

            # Inaccessible sentinel returns not_found
            code, blocked_read = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "read",
                {"document": "wxmp:90001099"},
                10,
            )
            assert code == 200
            assert blocked_read["ok"] is False
            assert blocked_read["status"] == "not_found"

            # 7. /mcp/federated: tools/list, default fanout search, explicit sources, prefix read("wxmp:<id>")
            fed_tl = await client.post(
                "/mcp/federated",
                headers=headers,
                json={"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}},
            )
            assert fed_tl.status_code == 200
            fed_tools = {t["name"]: t for t in fed_tl.json()["result"]["tools"]}
            assert "wechat-mp" in fed_tools["search"]["description"]
            assert "'wxmp:'" in fed_tools["read"]["description"]

            code, fed_search = await _mcp_call(
                client,
                "/mcp/federated",
                headers,
                "search",
                {"query": "液冷"},
                12,
            )
            assert code == 200
            assert fed_search["ok"] is True
            assert fed_search["source_status"]["wechat-mp"]["ok"] is True
            assert any(r["document_id"] == "wxmp:90001001" for r in fed_search["results"])
            fed_src = next(s for s in fed_search["_sources"] if s["document_id"] == "wxmp:90001001")
            assert fed_src["identifier"] == "wxmp:90001001"
            assert fed_src["publisher"] == "本分阿卓"
            assert fed_src["identity"] == "news"
            assert fed_src["private"] is True

            code, fed_explicit = await _mcp_call(
                client,
                "/mcp/federated",
                headers,
                "search",
                {"query": "液冷", "params": {"sources": ["wechat-mp"], "sender": "本分阿卓"}},
                13,
            )
            assert code == 200
            assert fed_explicit["ok"] is True
            assert [r["document_id"] for r in fed_explicit["results"]] == ["wxmp:90001001"]

            code, fed_read = await _mcp_call(
                client,
                "/mcp/federated",
                headers,
                "read",
                {"document": "wxmp:90001001", "params": {"offset": 0, "max_chars": 30}},
                14,
            )
            assert code == 200
            assert fed_read["ok"] is True
            assert fed_read["document"]["document_id"] == "wxmp:90001001"
            assert len(fed_read["document"]["content"]) == 30
            assert fed_read["_sources"][0]["identifier"] == "alphaengine:90001001"

            # 8. Provenance expansion: dalton_wechat_mp and dalton_alphaengine produce the same identifier
            wx_prov = expand_declared_sources(
                "dalton_wechat_mp",
                "search",
                json.dumps(kw_res, ensure_ascii=False),
                tool_call_id="tc-wx",
            )
            ae_prov = expand_declared_sources(
                "dalton_alphaengine",
                "search_library",
                json.dumps(
                    {
                        "ok": True,
                        "_sources": [
                            {
                                "source_type": "research_doc",
                                "identity": "news",
                                "identifier": "alphaengine:90001001",
                                "document_id": "alphaengine:90001001",
                                "title": "GB200 液冷与光模块产业链深度拆解",
                                "publisher": "本分阿卓",
                                "as_of": "2026-12-01",
                                "private": True,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                tool_call_id="tc-ae",
            )
            assert len(wx_prov) == 2
            assert wx_prov[0].identifier == "alphaengine:90001001"
            assert wx_prov[0].identifier == ae_prov[0].identifier
            assert wx_prov[0].source_type == "research_doc"
            assert wx_prov[0].detail == "news"

            # 9. Data map rendering includes 公众号文章库 & all route mentions it
            caps = effective_capabilities()
            routes = data_map_builder.merge_catalog_routes(catalog_routes=None, capabilities=caps)
            all_row = next(r for r in routes if r["id"] == "all")
            assert "+wechat-mp" in all_row["rules"]
            assert "公众号文章库联搜" in all_row["description"]

            md = data_map_builder.render_data_map_markdown(
                catalog_routes=None,
                health_map={"wechat-mp": {"status": "available"}},
                capabilities=caps,
            )
            assert (
                "`wechat-mp`[research/公众号文章库|可用|`dalton_wechat_mp`]:"
                "已配置投研公众号每日归档全文与向量检索，查产业拆解与买方随笔"
            ) in md
            assert "公众号文章库联搜" in md

            # Only dalton_wechat_mp (optional supplemental source) does NOT trigger topic-research internal-memory branch
            assert decide_topic_research_internal_memory(
                {"dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]}},
                frozenset(),
            ) == {"run": False, "mode": "skip", "discovery_status": "ok"}
            assert decide_topic_research_internal_memory(
                {
                    "dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]},
                    "dalton_research_all": {"enabled": True, "tools": ["search"]},
                },
                frozenset(),
            ) == {"run": False, "mode": "skip", "discovery_status": "ok"}

            # 10. Health probe over real ASGI HTTP transport calls /mcp/wechat-mp list(limit=1)
            probed: list[tuple[str, str, dict[str, Any]]] = []

            async def _http_rh_caller(
                conn_id: str,
                op_name: str,
                args: dict[str, Any],
                *,
                timeout_s: float = 10.0,
            ) -> dict[str, Any]:
                _ = timeout_s
                probed.append((conn_id, op_name, dict(args)))
                if conn_id == "wechat-mp":
                    _, payload = await _mcp_call(client, "/mcp/wechat-mp", headers, op_name, dict(args), 99)
                    return payload
                return {"ok": True, "results": [{"document_id": f"{conn_id}:1", "date": "2026-12-01"}]}

            async def _fake_bridge_caller(
                tool_name: str,
                args: dict[str, Any],
                *,
                timeout_s: float = 10.0,
            ) -> dict[str, Any]:
                _ = (tool_name, args, timeout_s)
                return {"ok": True, "results": [{"document_id": "bridge:1", "date": "2026-12-01"}]}

            async def _ok_probe(*, timeout_s: float = 10.0) -> dict[str, Any]:
                _ = timeout_s
                return {"latest_date": "2026-12-01"}

            summary = await data_map_health.run_all_health_checks(
                bridge_caller=_fake_bridge_caller,
                research_host_caller=_http_rh_caller,
                web_search_prober=_ok_probe,
                x_search_prober=_ok_probe,
                market_quote_prober=_ok_probe,
                sec_filings_prober=_ok_probe,
                persist=False,
            )
            assert ("wechat-mp", "list", {"limit": 1}) in probed
            by_id = {row["source_id"]: row for row in summary["results"]}
            assert by_id["wechat-mp"]["status"] == "available"
            assert by_id["wechat-mp"]["latest_date"] == "2026-12-01"

    asyncio.run(_exercise())


def test_wechat_mp_readonly_missing_db_health_unavailable_and_empty_db_returns_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "1")

    empty_root = tmp_path / "empty_research_home"
    cfg = ResearchHostConfig(
        data_root=empty_root,
        code_root=CODE_ROOT,
        mcp_token="test-mcp-token",
        admin_token="test-admin-token",
        profile=DeploymentProfile.EVERFLOW,
    )
    rt = ResearchHostRuntime(cfg)
    app = create_app(runtime=rt)
    from src.dalton.sandbox_caller_identity import sign_caller_token

    int_tok = sign_caller_token({"user": "wechat-test-int", "tier": "internal"}, admin_token=cfg.admin_token)
    assert int_tok is not None
    headers = {
        "Authorization": "Bearer test-mcp-token",
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": int_tok,
    }

    async def _exercise_missing() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            # Missing index: list reports source_missing error so health probes mark unavailable
            code, res_list = await _mcp_call(client, "/mcp/wechat-mp", headers, "list", {"limit": 5}, 1)
            assert code == 200
            assert res_list["ok"] is False
            assert res_list["status"] == "source_missing"
            assert "索引不存在" in res_list["error"]
            assert res_list["results"] == []

            code, res_search = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "search",
                {"query": "算力"},
                2,
            )
            assert code == 200
            assert res_search["ok"] is True
            assert res_search["status"] == "empty"

            code, res_read = await _mcp_call(
                client,
                "/mcp/wechat-mp",
                headers,
                "read",
                {"document": "wxmp:missing"},
                3,
            )
            assert code == 200
            assert res_read["ok"] is False
            assert res_read["status"] == "not_found"

            # Health probe marks wechat-mp unavailable when index file does not exist
            async def _http_rh_caller(
                conn_id: str,
                op_name: str,
                args: dict[str, Any],
                *,
                timeout_s: float = 10.0,
            ) -> dict[str, Any]:
                _ = timeout_s
                if conn_id == "wechat-mp":
                    _, payload = await _mcp_call(client, "/mcp/wechat-mp", headers, op_name, dict(args), 98)
                    return payload
                return {"ok": True, "results": [{"document_id": f"{conn_id}:1", "date": "2026-12-01"}]}

            async def _fake_bridge_caller(
                tool_name: str,
                args: dict[str, Any],
                *,
                timeout_s: float = 10.0,
            ) -> dict[str, Any]:
                _ = (tool_name, args, timeout_s)
                return {"ok": True, "results": [{"document_id": "bridge:1", "date": "2026-12-01"}]}

            async def _ok_probe(*, timeout_s: float = 10.0) -> dict[str, Any]:
                _ = timeout_s
                return {"latest_date": "2026-12-01"}

            summary = await data_map_health.run_all_health_checks(
                bridge_caller=_fake_bridge_caller,
                research_host_caller=_http_rh_caller,
                web_search_prober=_ok_probe,
                x_search_prober=_ok_probe,
                market_quote_prober=_ok_probe,
                sec_filings_prober=_ok_probe,
                persist=False,
            )
            by_id = {row["source_id"]: row for row in summary["results"]}
            assert by_id["wechat-mp"]["status"] == "unavailable"

    asyncio.run(_exercise_missing())
    assert not (empty_root / "state" / "wechat-mp" / "index.sqlite").exists()

    # Once the index DB exists but has 0 matching rows, list returns ok=True, status='empty'
    store_mod = _load_plugin_module("test_wxmp_empty_db_store", "store.py")
    with store_mod.Store(root=empty_root, code_root=CODE_ROOT).connect(write=True):
        pass
    assert (empty_root / "state" / "wechat-mp" / "index.sqlite").is_file()

    async def _exercise_initialized_empty() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8951",
        ) as client:
            code, res_list = await _mcp_call(client, "/mcp/wechat-mp", headers, "list", {"limit": 5}, 4)
            assert code == 200
            assert res_list["ok"] is True
            assert res_list["status"] == "empty"
            assert res_list["results"] == []

    asyncio.run(_exercise_initialized_empty())


def test_unmounted_or_disabled_leaves_core_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "core")

    baseline_fp = capabilities_fingerprint()
    baseline_caps = effective_capabilities()
    baseline_routes = data_map_builder.merge_catalog_routes(catalog_routes=None, capabilities=baseline_caps)
    baseline_md = data_map_builder.render_data_map_markdown(catalog_routes=None, capabilities=baseline_caps)

    assert load_extra_plugin_dalton_specs() == ()
    assert extra_research_connector_specs() == ()
    assert extra_data_map_specs() == ()
    assert extra_trusted_provenance_servers() == frozenset()
    assert is_research_source_enabled("wechat-mp") is False
    assert all(r["id"] != "wechat-mp" for r in baseline_routes)
    assert "wechat-mp" not in baseline_md
    assert "公众号" not in baseline_md
    assert (
        expand_declared_sources(
            "dalton_wechat_mp",
            "search",
            json.dumps({"ok": True, "_sources": [{"identifier": "alphaengine:1", "identity": "news"}]}),
        )
        == []
    )

    rt_unmounted = ResearchHostRuntime(
        ResearchHostConfig(
            data_root=tmp_path / "core_unmounted",
            mcp_token="tok",
            admin_token="adm",
            profile=DeploymentProfile.CORE,
        )
    )
    assert rt_unmounted.loaded_extra_plugin_connectors == []
    assert "wechat-mp" not in rt_unmounted.registry.connectors

    # Even when DALTON_EXTRA_PLUGINS_DIR is set, Core default stays disabled (core_default=false)
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    assert capabilities_fingerprint() == baseline_fp
    assert is_bundled_plugin_enabled_by_capability("dalton-wechat-mp") is False
    assert is_mcp_server_enabled_by_capability("dalton_wechat_mp") is False
    assert is_research_source_enabled("wechat-mp") is False
    assert (
        data_map_builder.render_data_map_markdown(catalog_routes=None, capabilities=baseline_caps)
        == baseline_md
    )

    # And Everflow with explicit DALTON_PLUGIN_WECHAT_MP_ENABLED=0 also stays disabled
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "0")
    assert is_research_source_enabled("wechat-mp") is False
    assert "dalton_wechat_mp" not in extra_trusted_provenance_servers()


def test_unmounted_federated_tmtb_and_funda_keep_document_id_identifier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without extra plugins mounted, TMTB and FUNDA federated `_sources.identifier` stay `tmtb:` / `funda:`."""
    from src.dalton.capabilities import CapabilityId

    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8951")

    rt = ResearchHostRuntime(
        ResearchHostConfig(
            data_root=tmp_path / "unmounted_fed_home",
            mcp_token="tok",
            admin_token="adm",
            profile=DeploymentProfile.EVERFLOW,
        )
    )
    assert rt.loaded_extra_plugin_connectors == []
    assert "wechat-mp" not in rt.registry.connectors

    async def _fake_tmtb_leg(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        caller_key: str,
    ) -> dict[str, Any]:
        _ = (query, start, end, limit, params, caller_key)
        return {
            "ok": True,
            "status": "ok",
            "results": [
                {
                    "document_id": "tmtb:778899",
                    "canonical_id": "alphaengine:778899",
                    "source": "tmtb",
                    "original_source": "TMTB",
                    "title": "TMTB 算力跟踪",
                    "date": "2026-12-01",
                }
            ],
        }

    async def _fake_funda_leg(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        caller_key: str,
    ) -> dict[str, Any]:
        _ = (query, start, end, limit, params, caller_key)
        return {
            "ok": True,
            "status": "ok",
            "results": [
                {
                    "document_id": "funda:42",
                    "canonical_id": "https://fundaai.substack.com/p/demo-42",
                    "url": "https://fundaai.substack.com/p/demo-42",
                    "source": "funda-ai",
                    "original_source": "FUNDA AI",
                    "title": "FUNDA AI 拆解",
                    "date": "2026-12-01",
                }
            ],
        }

    rt.registry.register_federated_source(
        "tmtb",
        CapabilityId.TMTB,
        search_fn=_fake_tmtb_leg,
        prefixes=("tmtb",),
        top_level_block=False,
        fuse_local=True,
        provenance_identity="internal_note",
        external_readable=True,
    )
    rt.registry.register_federated_source(
        "funda-ai",
        CapabilityId.FUNDA_AI,
        search_fn=_fake_funda_leg,
        prefixes=("funda",),
        top_level_block=False,
        fuse_local=True,
        provenance_identity="internal_note",
        external_readable=True,
    )

    from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity

    _id_tok = CURRENT_CALLER_IDENTITY.set(CallerIdentity(verified=True, user="u-int", tier="internal"))
    try:
        res = asyncio.run(
            rt.federated_connector.call_tool(
                "search",
                {"query": "算力", "params": {"sources": ["tmtb", "funda-ai"]}},
                active_caps=frozenset({CapabilityId.TMTB, CapabilityId.FUNDA_AI}),
            )
        )
    finally:
        CURRENT_CALLER_IDENTITY.reset(_id_tok)
    assert res["ok"] is True
    by_doc = {s["document_id"]: s for s in res["_sources"]}
    assert by_doc["tmtb:778899"]["identifier"] == "tmtb:778899"
    assert by_doc["funda:42"]["identifier"] == "funda:42"


def test_run_wechat_mp_sync_env_file_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run_wechat_mp_sync.py` loads env files before `setdefault` so host env overrides repo defaults."""
    import os
    from types import SimpleNamespace

    _reset_env(monkeypatch)
    custom_code = tmp_path / "custom_runtime"
    custom_plugins = tmp_path / "custom_plugins"
    host_env_file = tmp_path / "research-host.env"
    host_env_file.write_text(
        f"DALTON_RESEARCH_CODE={custom_code}\nDALTON_EXTRA_PLUGINS_DIR={custom_plugins}\n",
        encoding="utf-8",
    )
    repo_env_file = tmp_path / "repo.env"
    repo_env_file.write_text("DALTON_RESEARCH_CODE=/should/not/override\n", encoding="utf-8")

    monkeypatch.setenv("DALTON_RESEARCH_HOST_ENV_FILE", str(host_env_file))
    monkeypatch.setenv("DALTON_REPO_ENV_FILE", str(repo_env_file))

    entry_path = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "run_wechat_mp_sync.py"
    spec = importlib.util.spec_from_file_location("test_run_wechat_mp_sync_mod", entry_path)
    assert spec is not None and spec.loader is not None
    entry_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry_mod)

    observed: dict[str, str] = {}

    class _StubLoader:
        def exec_module(self, mod: Any) -> None:
            def _stub_main(argv: list[str] | None = None) -> int:
                _ = argv
                observed["DALTON_RESEARCH_CODE"] = os.environ.get("DALTON_RESEARCH_CODE", "")
                observed["DALTON_EXTRA_PLUGINS_DIR"] = os.environ.get("DALTON_EXTRA_PLUGINS_DIR", "")
                return 0

            mod.main = _stub_main

    monkeypatch.setattr(
        entry_mod.importlib.util,
        "spec_from_file_location",
        lambda name, path: SimpleNamespace(loader=_StubLoader()),
    )
    monkeypatch.setattr(
        entry_mod.importlib.util,
        "module_from_spec",
        lambda _spec: SimpleNamespace(),
    )

    try:
        rc = entry_mod.main([])
    finally:
        os.environ.pop("DALTON_RESEARCH_CODE", None)
        os.environ.pop("DALTON_EXTRA_PLUGINS_DIR", None)
    assert rc == 0
    assert observed["DALTON_RESEARCH_CODE"] == str(custom_code)
    assert observed["DALTON_EXTRA_PLUGINS_DIR"] == str(custom_plugins)


def test_content_assembly_wechat_mp_runtime_switch_enabled_and_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`<!-- DALTON_CAP:wechat_mp -->` follows `is_research_source_enabled('wechat-mp')` across skill texts."""
    from src.dalton.capabilities import CapabilityId
    from src.dalton.content_assembly import assemble_markdown_text

    sample = (
        "head<!-- DALTON_CAP:wechat_mp -->+wxmp<!-- DALTON_CAP_ELSE -->-off<!-- /DALTON_CAP -->tail"
    )
    evidence_path = (
        REPO_ROOT / "plugins/dalton/skills/dalton-conventions/references/evidence-and-sources.md"
    )
    richard_skill_path = (
        REPO_ROOT / "plugins/dalton/skills/dalton-richard-coverage-weekly/SKILL.md"
    )
    richard_auto_path = (
        REPO_ROOT
        / "plugins/dalton/skills/dalton-richard-coverage-weekly/references/automation_instruction.md"
    )
    everflow_caps = frozenset(CapabilityId) - {CapabilityId.TRANSCRIPTION}

    # 1. Enabled in Everflow with research host active
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8788")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "true")

    assert assemble_markdown_text(sample, capabilities=everflow_caps) == "head+wxmptail"
    for b4 in (True, False):
        rendered_ev = assemble_markdown_text(
            evidence_path.read_text(encoding="utf-8"),
            path=evidence_path,
            capabilities=everflow_caps,
            runtime_flags={"batch4_connectors": b4},
        )
        assert "`dalton_wechat_mp`" in rendered_ev
        assert "`wxmp:<id>`" in rendered_ev
    rendered_skill = assemble_markdown_text(
        richard_skill_path.read_text(encoding="utf-8"),
        path=richard_skill_path,
        capabilities=everflow_caps,
    )
    assert "`dalton_wechat_mp` 公众号文章库" in rendered_skill
    assert "`wxmp:<id>`" in rendered_skill
    rendered_auto = assemble_markdown_text(
        richard_auto_path.read_text(encoding="utf-8"),
        path=richard_auto_path,
        capabilities=everflow_caps,
    )
    assert "`dalton_wechat_mp` 公众号文章库" in rendered_auto

    # 2. Explicitly disabled in Everflow
    monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "false")
    assert assemble_markdown_text(sample, capabilities=everflow_caps) == "head-offtail"
    for b4 in (True, False):
        rendered_ev_off = assemble_markdown_text(
            evidence_path.read_text(encoding="utf-8"),
            path=evidence_path,
            capabilities=everflow_caps,
            runtime_flags={"batch4_connectors": b4},
        )
        assert "dalton_wechat_mp" not in rendered_ev_off
        assert "wxmp:<id>" not in rendered_ev_off
    rendered_skill_off = assemble_markdown_text(
        richard_skill_path.read_text(encoding="utf-8"),
        path=richard_skill_path,
        capabilities=everflow_caps,
    )
    assert "dalton_wechat_mp" not in rendered_skill_off
    assert "wxmp:<id>" not in rendered_skill_off
    rendered_auto_off = assemble_markdown_text(
        richard_auto_path.read_text(encoding="utf-8"),
        path=richard_auto_path,
        capabilities=everflow_caps,
    )
    assert "dalton_wechat_mp" not in rendered_auto_off

    # 3. Core profile default (off)
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    core_caps = frozenset({CapabilityId.COMPANY_WIKI})
    assert assemble_markdown_text(sample, capabilities=core_caps) == "head-offtail"
    rendered_core_ev = assemble_markdown_text(
        evidence_path.read_text(encoding="utf-8"),
        path=evidence_path,
        capabilities=core_caps,
    )
    assert "dalton_wechat_mp" not in rendered_core_ev


def test_connector_transport_wechat_mp_route_and_nested_params(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`connector_transport` routes `wechat-mp` -> `dalton_wechat_mp` and preserves nested `params`."""
    from unittest.mock import create_autospec

    ct_path = (
        REPO_ROOT / "plugins/dalton/skills/dalton-conventions/scripts/connector_transport.py"
    )
    spec = importlib.util.spec_from_file_location("test_ct_wechat_mp_mod", ct_path)
    assert spec is not None and spec.loader is not None
    ct = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ct)

    assert ct.ROUTE_TO_DEDICATED_SERVER["wechat-mp"] == "dalton_wechat_mp"
    assert "dalton_wechat_mp" in ct._NESTED_PARAMS_SERVERS

    srv, tool, call_args = ct._prepare_research_dedicated_args(
        "wechat-mp",
        "search",
        {
            "query": "液冷",
            "start": "2026-12-01",
            "end": "2026-12-05",
            "limit": 20,
            "params": {"sender": "本分阿卓", "search_mode": "keyword"},
        },
    )
    assert (srv, tool) == ("dalton_wechat_mp", "search")
    assert call_args == {
        "query": "液冷",
        "start": "2026-12-01",
        "end": "2026-12-05",
        "limit": 20,
        "params": {"sender": "本分阿卓", "search_mode": "keyword"},
    }
    assert "sender" not in call_args

    # Top-level non-standard filter keys also nest under `params` instead of staying flat
    _, _, nested_from_top = ct._prepare_research_dedicated_args(
        "wechat-mp",
        "search",
        {"query": "液冷", "sender": "本分阿卓"},
    )
    assert nested_from_top == {"query": "液冷", "params": {"sender": "本分阿卓"}}

    cfg_path = tmp_path / "mcp_client_config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "servers": {
                    "dalton_wechat_mp": {
                        "enabled": True,
                        "tools": ["search", "read", "list"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def _mcp_call_sig(server_name: str, tool_name: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        return False, {}

    mcp_stub = create_autospec(_mcp_call_sig, spec_set=True)
    mcp_stub.return_value = (False, {"ok": True, "results": [{"document_id": "wxmp:90001001"}]})
    monkeypatch.setattr(ct, "_resolve_mcp_callable", lambda _srv: (mcp_stub, ""))

    res = ct.call_research_route(
        "wechat-mp",
        "search",
        {"query": "液冷", "params": {"sender": "本分阿卓"}},
        config_path=str(cfg_path),
    )
    assert res["ok"] is True
    mcp_stub.assert_called_once_with(
        "dalton_wechat_mp",
        "search",
        {"query": "液冷", "params": {"sender": "本分阿卓"}},
    )
