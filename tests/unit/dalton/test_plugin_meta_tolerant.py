"""Regression tests for DALTON-HOOK(plugin-meta-tolerant).

During rolling deploys, an older backend process reading a newer mounted
``plugins/*/plugin.json`` must ignore unknown keys under
``extensions["ai.langalpha"]`` with a debug log rather than dropping the
bundled MCP server, while keeping strict validation on known ``ServerMeta``
fields and on ``mcp.json`` itself.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from ptc_agent.config import plugins as bundles
from src.server.services.plugins.mcp import validate_mcp_document


def _write_bundle(root: Path, name: str, *, manifest: dict, mcp: dict) -> Path:
    bundle = root / name
    bundle.mkdir(parents=True)
    (bundle / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (bundle / "mcp.json").write_text(json.dumps(mcp), encoding="utf-8")
    return bundle


def test_plugin_meta_ignores_unknown_extension_keys_and_logs_debug(
    monkeypatch, tmp_path: Path, caplog
) -> None:
    root = tmp_path / "plugins"
    root.mkdir()
    monkeypatch.setattr(bundles, "BUNDLES_DIR", root)

    _write_bundle(
        root,
        "rolling",
        manifest={
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "rolling",
            "extensions": {
                "ai.langalpha": {
                    "future_ns_flag": True,
                    "servers": {
                        "alpha": {
                            "description": "alpha desc",
                            "instruction": "alpha instr",
                            "tool_exposure_mode": "detailed",
                            "future_blueprints": [{"name": "X"}],
                        }
                    },
                }
            },
        },
        mcp={
            "mcpServers": {
                "alpha": {
                    "type": "stdio",
                    "command": "uv",
                    "args": ["run", "python", "alpha.py"],
                }
            }
        },
    )

    with caplog.at_level(logging.DEBUG, logger="ptc_agent.config.plugins"):
        servers = bundles.bundled_mcp_servers()

    assert [s.name for s in servers] == ["alpha"]
    assert servers[0].description == "alpha desc"
    assert servers[0].instruction == "alpha instr"
    assert servers[0].tool_exposure_mode == "detailed"
    debug_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("future_blueprints" in msg for msg in debug_msgs)
    assert any("future_ns_flag" in msg for msg in debug_msgs)


def test_plugin_meta_keeps_known_field_validation_and_closed_mcp_json(
    monkeypatch, tmp_path: Path
) -> None:
    root = tmp_path / "plugins"
    root.mkdir()
    monkeypatch.setattr(bundles, "BUNDLES_DIR", root)

    _write_bundle(
        root,
        "strict",
        manifest={
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "strict",
            "extensions": {
                "ai.langalpha": {
                    "servers": {
                        "bad_known": {"auth": "unknown_auth_mode"},
                        "good": {"description": "ok"},
                    }
                }
            },
        },
        mcp={
            "mcpServers": {
                "bad_known": {
                    "type": "streamable-http",
                    "url": "https://bad.example/mcp",
                },
                "good": {
                    "type": "stdio",
                    "command": "uv",
                    "args": ["run", "python", "good.py"],
                },
            }
        },
    )

    servers = bundles.bundled_mcp_servers()
    assert [s.name for s in servers] == ["good"]

    # mcp.json remains closed (additionalProperties: false).
    raw_mcp = json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
            "mcpServers": {
                "good": {
                    "type": "streamable-http",
                    "url": "https://good.example/mcp",
                    "unexpected_mcp_key": True,
                }
            },
        }
    ).encode("utf-8")
    _, plans, _ = validate_mcp_document(
        raw_mcp,
        plugin_schema="https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
    )
    assert len(plans) == 1
    assert plans[0].skip_code == "schema"


def test_plugin_meta_rejects_auth_server_when_tools_typo_leaves_allowlist_missing(
    monkeypatch, tmp_path: Path, caplog
) -> None:
    """Typoing ``tools`` as ``tool`` on an ``auth``-protected server must drop the server,
    while unknown descriptive fields on an authorized or plain server still load."""
    root = tmp_path / "plugins"
    root.mkdir()
    monkeypatch.setattr(bundles, "BUNDLES_DIR", root)

    _write_bundle(
        root,
        "auth-guard",
        manifest={
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "auth-guard",
            "extensions": {
                "ai.langalpha": {
                    "servers": {
                        "typo_auth": {
                            "description": "relay server with typoed allowlist key",
                            "auth": "firecrawl_account",
                            "tool": ["firecrawl_scrape"],
                        },
                        "valid_auth": {
                            "description": "relay server with valid allowlist and unknown descriptive field",
                            "auth": "firecrawl_account",
                            "tools": ["firecrawl_scrape"],
                            "future_summary_badge": "beta",
                        },
                        "plain_extra": {
                            "description": "plain server with unknown descriptive field",
                            "future_summary_badge": "beta",
                        },
                    }
                }
            },
        },
        mcp={
            "mcpServers": {
                "typo_auth": {
                    "type": "streamable-http",
                    "url": "https://typo.example/mcp",
                },
                "valid_auth": {
                    "type": "streamable-http",
                    "url": "https://valid.example/mcp",
                },
                "plain_extra": {
                    "type": "stdio",
                    "command": "uv",
                    "args": ["run", "python", "plain.py"],
                },
            }
        },
    )

    with caplog.at_level(logging.DEBUG, logger="ptc_agent.config.plugins"):
        servers = bundles.bundled_mcp_servers()

    assert [s.name for s in servers] == ["valid_auth", "plain_extra"]
    assert servers[0].auth == "firecrawl_account"
    assert servers[0].tools == ["firecrawl_scrape"]
    debug_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("future_summary_badge" in msg for msg in debug_msgs)
