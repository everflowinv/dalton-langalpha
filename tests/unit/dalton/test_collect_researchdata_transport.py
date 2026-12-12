"""collect.py 的调用路解析：经沙箱 mcp_client 运行时调用，不可用时启动即一次性报配置错误。"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from harness.core.sandbox import mcp_client_runtime

REPO_ROOT = Path(__file__).resolve().parents[3]
COLLECT_SCRIPT_PATH = (
    REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-thesis-delta" / "scripts" / "collect.py"
)


def _load_collect_module():
    spec = importlib.util.spec_from_file_location("dalton_thesis_delta_collect", COLLECT_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_mcp_call(server_name: str, tool_name: str, arguments: dict[str, Any]) -> Any:
    """call_mcp_tool_with_error_flag 的同签名替身：返回专用连接器工具的 (is_error, 值)。"""
    assert server_name == "dalton_company_wiki"
    assert tool_name in ("list", "search")
    return False, {"ok": True, "status": "ok", "results": [{"document_id": "wiki:x", "title": "t"}]}


def _install_wrapper_modules(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mcp_client = types.ModuleType("mcp_client")
    mcp_client.call_mcp_tool_with_error_flag = create_autospec(
        mcp_client_runtime.call_mcp_tool_with_error_flag, side_effect=_fake_mcp_call
    )
    monkeypatch.setitem(sys.modules, "mcp_client", mcp_client)
    config = tmp_path / "mcp_client_config.json"
    config.write_text(
        json.dumps(
            {
                "workspace_id": "ws",
                "servers": {
                    "dalton_company_wiki": {
                        "enabled": True,
                        "tools": [
                            {"name": "list", "inputSchema": {"properties": {"limit": {}}}},
                            {"name": "search", "inputSchema": {"properties": {"query": {}, "limit": {}}}},
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(config))


def test_routes_through_sandbox_mcp_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """默认经沙箱 mcp_client.call_mcp_tool_with_error_flag 调用专用连接器。"""
    collect_mod = _load_collect_module()
    _install_wrapper_modules(monkeypatch, tmp_path)

    transport = collect_mod.resolve_researchdata_transport()
    assert transport["mode"] == "dedicated"
    assert callable(transport["call"])

    res = collect_mod.call_bridge_jsonrpc(
        "research", {"route": "company-wiki", "operation": "list", "limit": 1}
    )
    assert res["ok"] is True
    assert res["status"] == "ok"
    assert res["data"]["results"][0]["document_id"] == "wiki:x"
    # 按 (server, tool, arguments) 被调用，走专用连接器
    sys.modules["mcp_client"].call_mcp_tool_with_error_flag.assert_called_once_with(
        "dalton_company_wiki", "list", {"limit": 1}
    )


def test_both_transports_unavailable_fails_fast_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """mcp_client 运行时不可用时，collect 启动即返回一次配置错误，不逐来源失败。"""
    collect_mod = _load_collect_module()
    monkeypatch.delenv("PTC_WORKSPACE_CONFIG", raising=False)
    monkeypatch.delitem(sys.modules, "mcp_client", raising=False)
    monkeypatch.setattr(collect_mod, "collect_internal_and_ae", create_autospec(collect_mod.collect_internal_and_ae))
    monkeypatch.setattr(collect_mod, "collect_sec_filings", create_autospec(collect_mod.collect_sec_filings))
    monkeypatch.setattr(
        collect_mod, "fetch_consensus_snapshot", create_autospec(collect_mod.fetch_consensus_snapshot)
    )

    rc = collect_mod.cmd_collect(
        argparse.Namespace(
            ticker="META",
            workspace_dir=str(tmp_path),
            since="2026-10-21",
            run_id="20261027-0310",
            no_ae=False,
            no_web=True,
            json=True,
        )
    )
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "researchdata_transport_unconfigured"
    assert out["ok"] is False
    # 未进入任何来源采集：一次性配置错误，而不是 7 个来源各失败一次
    collect_mod.collect_internal_and_ae.assert_not_called()
    collect_mod.collect_sec_filings.assert_not_called()

    per_call = collect_mod.call_bridge_jsonrpc("research", {"route": "tmtb", "operation": "search"})
    assert per_call["ok"] is False
    assert per_call["status"] == "researchdata_transport_unconfigured"


def test_wrapper_rejects_mcp_error_flag_through_the_real_settle_chain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """isError=true 的应答走运行时真实解包链（_settle_reply → _unwrap_mcp_content
    → _is_error_result）：解包值里没有任何错误标志，is_error 是唯一判据，
    collect 判失败并保留值里的错误文本。"""
    collect_mod = _load_collect_module()
    _install_wrapper_modules(monkeypatch, tmp_path)
    mcp_client = sys.modules["mcp_client"]

    # 1. 线上事故形态：isError=true, content=[], structuredContent={"message": ...}
    envelope = {
        "isError": True,
        "content": [],
        "structuredContent": {"message": "unauthorized"},
    }
    mcp_client.call_mcp_tool_with_error_flag = create_autospec(
        mcp_client_runtime.call_mcp_tool_with_error_flag,
        side_effect=lambda s, t, a: mcp_client_runtime._settle_reply(
            {"result": envelope}, s, t, a, with_flag=True
        ),
    )
    res = collect_mod.call_bridge_jsonrpc("research", {"route": "company-wiki", "operation": "list"})
    assert res["ok"] is False
    assert res["error"] == "unauthorized"
    assert res["data"] == {"message": "unauthorized"}

    # 2. 成功形态同链路：content 文本块解包为 {"ok": true, ...}，flag 为 False
    ok_envelope = {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    {"ok": True, "status": "ok", "results": [{"document_id": "wiki:x"}]}
                ),
            }
        ]
    }
    mcp_client.call_mcp_tool_with_error_flag.side_effect = (
        lambda s, t, a: mcp_client_runtime._settle_reply(
            {"result": ok_envelope}, s, t, a, with_flag=True
        )
    )
    res_ok = collect_mod.call_bridge_jsonrpc("research", {"route": "company-wiki", "operation": "list"})
    assert res_ok["ok"] is True
    assert res_ok["data"]["results"][0]["document_id"] == "wiki:x"


def test_transport_prefers_the_flag_preserving_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """运行时带 call_mcp_tool_with_error_flag 时，传输路选它而不是值通道。"""
    collect_mod = _load_collect_module()
    _install_wrapper_modules(monkeypatch, tmp_path)
    mcp_client = sys.modules["mcp_client"]
    mcp_client.call_mcp_tool_with_error_flag = create_autospec(
        mcp_client_runtime.call_mcp_tool_with_error_flag,
        return_value=(False, {"ok": True, "status": "ok", "results": []}),
    )

    transport = collect_mod.resolve_researchdata_transport()
    assert transport["mode"] == "dedicated"
    assert transport["call"] is mcp_client.call_mcp_tool_with_error_flag


def test_wrapper_still_fails_on_value_level_error_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """错误标志为 False 时，值里的非空 error / ok=False / error 状态仍判失败。"""
    collect_mod = _load_collect_module()
    _install_wrapper_modules(monkeypatch, tmp_path)
    flagged = sys.modules["mcp_client"].call_mcp_tool_with_error_flag
    flagged.side_effect = None

    # 解包后的 {"error": ...}（无 ok/status 字段）
    flagged.return_value = (False, {"error": "rate limit exceeded: 429"})
    res_unwrapped = collect_mod.call_bridge_jsonrpc("research", {"route": "company-wiki", "operation": "list"})
    assert res_unwrapped["ok"] is False
    assert res_unwrapped["status"] == "error"
    assert res_unwrapped["error"] == "rate limit exceeded: 429"


def test_missing_or_corrupt_workspace_config_fails_fast(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """PTC_WORKSPACE_CONFIG 指向的文件缺失或 JSON 损坏：启动探测即报
    researchdata_transport_unconfigured（含原因），不再认为调用路可用。"""
    collect_mod = _load_collect_module()
    _install_wrapper_modules(monkeypatch, tmp_path)

    # 1. 配置文件缺失
    missing = tmp_path / "nope" / "mcp_client_config.json"
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(missing))
    transport = collect_mod.resolve_researchdata_transport()
    assert transport["mode"] is None
    assert "无法读取工作区 MCP 配置" in transport["error"]
    assert str(missing) in transport["error"]
    assert collect_mod.call_bridge_jsonrpc("research", {"route": "tmtb"})["status"] == (
        "researchdata_transport_unconfigured"
    )

    # 2. JSON 损坏
    corrupt = tmp_path / "corrupt_config.json"
    corrupt.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(corrupt))
    transport_corrupt = collect_mod.resolve_researchdata_transport()
    assert transport_corrupt["mode"] is None
    assert "工作区 MCP 配置不可解析" in transport_corrupt["error"]

    # 3. cmd_collect 启动一次性报配置错误，不进入逐来源采集
    monkeypatch.setattr(
        collect_mod, "collect_internal_and_ae", create_autospec(collect_mod.collect_internal_and_ae)
    )
    rc = collect_mod.cmd_collect(
        argparse.Namespace(
            ticker="META",
            workspace_dir=str(tmp_path),
            since="2026-10-21",
            run_id="20261027-0310",
            no_ae=False,
            no_web=True,
            json=True,
        )
    )
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "researchdata_transport_unconfigured"
    assert "不可解析" in out["error"]
    collect_mod.collect_internal_and_ae.assert_not_called()


def test_wrapper_rejects_non_dict_result_as_format_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """非字典结果不默认 ok=True，按格式异常判失败。"""
    collect_mod = _load_collect_module()
    _install_wrapper_modules(monkeypatch, tmp_path)
    flagged = sys.modules["mcp_client"].call_mcp_tool_with_error_flag
    flagged.side_effect = None

    for bad_value in (["unexpected", "list"], 42, None, True):
        flagged.return_value = (False, bad_value)
        res = collect_mod.call_bridge_jsonrpc("research", {"route": "company-wiki", "operation": "list"})
        assert res["ok"] is False
        assert res["status"] == "invalid_format"
        assert res["error"]


def test_structurally_wrong_config_is_unconfigured_not_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """合法 JSON 但结构不对（顶层非对象 / null / servers 非对象）：启动探测报
    researchdata_transport_unconfigured 并说明结构错误，不抛 AttributeError。"""
    collect_mod = _load_collect_module()
    _install_wrapper_modules(monkeypatch, tmp_path)

    cases = {
        "top-level list": "[]",
        "top-level null": "null",
        "servers is a list": '{"servers": ["researchdata"]}',
    }
    for label, body in cases.items():
        config = tmp_path / "bad_config.json"
        config.write_text(body, encoding="utf-8")
        monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(config))
        transport = collect_mod.resolve_researchdata_transport()
        assert transport["mode"] is None, label
        assert "工作区 MCP 配置结构不对" in transport["error"], label
        assert str(config) in transport["error"], label
        per_call = collect_mod.call_bridge_jsonrpc("research", {"route": "tmtb"})
        assert per_call["status"] == "researchdata_transport_unconfigured", label


def test_missing_flag_entry_point_is_a_clear_error_without_wrapper_module(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """mcp_client 缺 call_mcp_tool_with_error_flag 时：connector_transport 与 collect 都报出
    缺的入口名，不回退到 tools.researchdata 包装模块。"""
    collect_mod = _load_collect_module()
    ct_spec = importlib.util.spec_from_file_location(
        "connector_transport_missing_flag",
        REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-conventions" / "scripts" / "connector_transport.py",
    )
    assert ct_spec is not None and ct_spec.loader is not None
    ct_mod = importlib.util.module_from_spec(ct_spec)
    ct_spec.loader.exec_module(ct_mod)

    _install_wrapper_modules(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, "mcp_client", types.ModuleType("mcp_client"))
    tools_pkg = types.ModuleType("tools")
    legacy_wrapper = types.ModuleType("tools.researchdata")
    legacy_wrapper._call_mcp_tool = create_autospec(  # type: ignore[attr-defined]
        mcp_client_runtime._call_mcp_tool
    )
    tools_pkg.researchdata = legacy_wrapper  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tools", tools_pkg)
    monkeypatch.setitem(sys.modules, "tools.researchdata", legacy_wrapper)

    transport = ct_mod.resolve_connector_transport("company-wiki")
    assert transport["mode"] is None
    assert "call_mcp_tool_with_error_flag" in transport["error"]

    collect_transport = collect_mod.resolve_researchdata_transport()
    assert collect_transport["mode"] is None
    assert "call_mcp_tool_with_error_flag" in collect_transport["error"]

    legacy_wrapper._call_mcp_tool.assert_not_called()


def test_legacy_researchdata_only_config_does_not_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """工作区仅配置已退役的 researchdata 时，不落回旧桥，启动探测与单次调用均报未配置。"""
    collect_mod = _load_collect_module()
    mcp_client = types.ModuleType("mcp_client")
    mcp_call = create_autospec(
        mcp_client_runtime.call_mcp_tool_with_error_flag,
        return_value=(False, {"ok": True, "status": "ok", "results": []}),
    )
    mcp_client.call_mcp_tool_with_error_flag = mcp_call
    monkeypatch.setitem(sys.modules, "mcp_client", mcp_client)

    cfg = tmp_path / "legacy_only.json"
    cfg.write_text(json.dumps({"servers": {"researchdata": {"enabled": True}}}), encoding="utf-8")
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg))

    transport = collect_mod.resolve_researchdata_transport()
    assert transport["mode"] is None
    assert "专用研究连接器" in transport["error"]

    res = collect_mod.call_bridge_jsonrpc(
        "research", {"route": "company-wiki", "operation": "list"}
    )
    assert res["ok"] is False
    assert res["status"] == "researchdata_transport_unconfigured"
    mcp_call.assert_not_called()
