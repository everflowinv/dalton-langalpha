"""DALTON-HOOK(browser-kill-switch): with ``features.browser`` off, the server
filters browser-only units out of the toolset table and still converges
non-browser units (e.g. ``gridcraft-cli``) under a distinct subset version.
With ``features.browser`` on, the full table converges as upstream."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import shlex
import tarfile
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from harness.core.paths import SandboxLayout
from harness.core.sandbox.sandbox import Sandbox
from harness.core.sandbox.runtime import ExecResult, SandboxRuntime
from harness.core.sandbox.toolset_runtime import cli, converge, units
from src.server.database import computer as computer_db
from src.server.services import browser_settings, browser_view, toolset
from src.server.services.computer_manager import ComputerManager
from src.server.services.computer_manager import _provisioning as provisioning_module

_INTERNAL_SRC = "/home/workspace/_internal/src"
_ORIG_BROWSER_ENABLED = toolset._browser_enabled


def _set_browser_enabled(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setattr(
        toolset,
        "_browser_enabled",
        create_autospec(_ORIG_BROWSER_ENABLED, return_value=enabled),
    )
    toolset.kind_served.cache_clear()


def _sandbox_double(
    *,
    serves_toolset: bool = True,
    exec_result: ExecResult | None = None,
) -> tuple[Sandbox, SandboxRuntime]:
    runtime = create_autospec(SandboxRuntime, instance=True)
    if exec_result is not None:
        runtime.exec_as_root.return_value = exec_result
    sandbox = create_autospec(Sandbox, instance=True)
    sandbox.serves_toolset = serves_toolset
    sandbox.sandbox_id = "sb-1"
    sandbox.runtime = runtime
    sandbox.layout = SandboxLayout("/home/workspace")
    return sandbox, runtime


def _argv(command: str) -> list[str]:
    assert command.startswith("cd / && ")
    return shlex.split(command[len("cd / && ") :])


def _make_tar_gz(path: Path, member: str, payload: bytes) -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo(name=member)
        info.size = len(payload)
        info.mode = 0o755
        archive.addfile(info, io.BytesIO(payload))
    raw = buf.getvalue()
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def _build_local_table(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    platform = converge.platform_name()
    assert platform is not None, "test host platform must be supported by toolset_runtime"

    expose_dir = tmp_path / "expose"
    expose_dir.mkdir()
    releases = tmp_path / "releases"
    releases.mkdir()

    # Fake Playwright Chrome target for chrome-for-testing link unit.
    chrome_target = tmp_path / "playwright" / "chromium-1" / "chrome-linux" / "chrome"
    chrome_target.parent.mkdir(parents=True)
    chrome_target.write_bytes(b"#!/bin/sh\necho chrome\n")
    chrome_target.chmod(0o755)

    # Fake agent-browser binary release.
    browser_bin = releases / "agent-browser"
    browser_payload = b"#!/bin/sh\necho agent-browser\n"
    browser_bin.write_bytes(browser_payload)
    browser_sha = hashlib.sha256(browser_payload).hexdigest()

    # Fake gridcraft-cli tar.gz release.
    gridcraft_tar = releases / "gridcraft-0.20.0.tar.gz"
    gridcraft_sha = _make_tar_gz(
        gridcraft_tar, "bin/gridcraft-cli", b"#!/bin/sh\necho gridcraft\n"
    )

    policy_content = {"SyncDisabled": True}
    policy_version = units.content_version({"content": policy_content})

    exposed = {
        "chrome-policy": expose_dir / "langalpha.json",
        "chrome-for-testing": expose_dir / "chrome-for-testing",
        "agent-browser": expose_dir / "agent-browser",
        "gridcraft-cli": expose_dir / "gridcraft-cli",
    }

    raw_table = {
        "schema": 1,
        "revision": 2,
        "units": [
            {
                "name": "chrome-policy",
                "version": policy_version,
                "kind": "file",
                "content": policy_content,
                "file": "langalpha.json",
                "mode": "0644",
                "expose": [str(exposed["chrome-policy"])],
            },
            {
                "name": "chrome-for-testing",
                "version": "1",
                "kind": "link",
                "target_glob": str(tmp_path / "playwright" / "chromium-*" / "chrome-linux*" / "chrome"),
                "file": "chrome",
                "expose": [str(exposed["chrome-for-testing"])],
            },
            {
                "name": "agent-browser",
                "version": "0.41.1",
                "kind": "binary",
                "platforms": {
                    platform: {"url": browser_bin.as_uri(), "sha256": browser_sha},
                },
                "file": "agent-browser",
                "mode": "0755",
                "expose": [str(exposed["agent-browser"])],
            },
            {
                "name": "gridcraft-cli",
                "version": "0.20.0",
                "kind": "tar_binary",
                "platforms": {
                    platform: {"url": gridcraft_tar.as_uri(), "sha256": gridcraft_sha},
                },
                "member": "bin/gridcraft-cli",
                "file": "gridcraft-cli",
                "mode": "0755",
                "expose": [str(exposed["gridcraft-cli"])],
            },
        ],
    }
    table_path = tmp_path / "units.json"
    table_path.write_text(json.dumps(raw_table), encoding="utf-8")
    return table_path, exposed


def test_target_version_distinguishes_filtered_subset_from_full_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full_table = units.load()
    filtered_table = units.without(full_table, units.BROWSER_UNITS)

    _set_browser_enabled(monkeypatch, False)
    off_target = toolset.target()
    off_units = [u["name"] for u in toolset._table().units]
    off_retry = toolset.retry_key("computer-1")
    off_args = toolset._cli_args()

    _set_browser_enabled(monkeypatch, True)
    on_target = toolset.target()
    on_units = [u["name"] for u in toolset._table().units]
    on_retry = toolset.retry_key("computer-1")
    on_args = toolset._cli_args()

    assert off_units == ["gridcraft-cli"]
    assert on_units == [u["name"] for u in full_table.units]
    assert set(on_units) - set(off_units) == units.BROWSER_UNITS
    assert off_target == filtered_table.version
    assert on_target == full_table.version
    assert off_target != on_target
    assert off_retry != on_retry
    assert off_args == (
        "--exclude",
        "agent-browser",
        "--exclude",
        "chrome-for-testing",
        "--exclude",
        "chrome-policy",
        "--exclude",
        "pyav",
    )
    assert on_args == ()


@pytest.mark.asyncio
async def test_kind_served_and_provisioning_still_converge_toolset_with_browser_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_browser_enabled(monkeypatch, False)
    monkeypatch.setattr(
        provisioning_module,
        "is_feature_enabled_system",
        create_autospec(provisioning_module.is_feature_enabled_system, return_value=False),
    )

    assert toolset.kind_served("docker") is True
    assert toolset.kind_served("ssh") is False

    converge_soon_stub = create_autospec(toolset.converge_soon, return_value=True)
    install_stub = create_autospec(browser_view.install_soon)
    keep_stub = create_autospec(browser_settings.keep)
    get_comp_stub = create_autospec(provisioning_module.get_computer)
    monkeypatch.setattr(toolset, "converge_soon", converge_soon_stub)
    monkeypatch.setattr(browser_view, "install_soon", install_stub)
    monkeypatch.setattr(browser_settings, "keep", keep_stub)
    monkeypatch.setattr(provisioning_module, "get_computer", get_comp_stub)

    binding = ComputerManager._binding_from_computer(
        "ws-1",
        {
            "computer_id": "computer-1",
            "user_id": "user-1",
            "name": "primary",
            "kind": "docker",
            "status": "running",
            "provider_ref": "sb-1",
            "config": {},
            "toolset_version": None,
        },
    )
    sandbox, _ = _sandbox_double(serves_toolset=True)

    await ComputerManager._after_machine_sync(binding, sandbox)
    converge_soon_stub.assert_called_once_with(sandbox, "computer-1", None)
    install_stub.assert_not_called()
    keep_stub.assert_not_awaited()

    manager = create_autospec(ComputerManager, instance=True)
    await ComputerManager._keep_published_browser_settings(manager, binding, sandbox)
    assert converge_soon_stub.call_count == 2
    get_comp_stub.assert_not_awaited()


@pytest.mark.asyncio
async def test_converge_and_stamp_filters_browser_units_when_browser_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full_target = units.version(units.load())
    _set_browser_enabled(monkeypatch, False)
    filtered_target = toolset.target()
    assert filtered_target != full_target

    payload = json.dumps(
        {
            "version": filtered_target,
            "target": filtered_target,
            "units": {"gridcraft-cli": "installed"},
        }
    )
    sandbox, runtime = _sandbox_double(
        serves_toolset=True,
        exec_result=ExecResult(stdout=payload, stderr="", exit_code=0),
    )
    stamp_stub = create_autospec(computer_db.stamp_computer_toolset_version, return_value=True)
    monkeypatch.setattr(computer_db, "stamp_computer_toolset_version", stamp_stub)

    outcome = await toolset.converge_and_stamp(runtime, _INTERNAL_SRC, "computer-1", "sb-1")
    assert outcome is toolset.Outcome.CURRENT
    stamp_stub.assert_awaited_once_with("computer-1", "sb-1", filtered_target)

    argv = _argv(runtime.exec_as_root.await_args.args[0])
    assert argv[-9:] == [
        "converge",
        "--exclude",
        "agent-browser",
        "--exclude",
        "chrome-for-testing",
        "--exclude",
        "chrome-policy",
        "--exclude",
        "pyav",
    ]

    # A computer already stamped at the filtered subset skips; one stamped at the
    # full table does NOT match the filtered target and schedules converge.
    assert toolset.converge_soon(sandbox, "computer-1", filtered_target) is False
    run_stub = create_autospec(toolset.converge_and_stamp, return_value=toolset.Outcome.CURRENT)
    monkeypatch.setattr(toolset, "converge_and_stamp", run_stub)
    assert toolset.converge_soon(sandbox, "computer-1", full_target) is True
    await asyncio.gather(*toolset._CONVERGES, return_exceptions=True)


@pytest.mark.asyncio
async def test_converge_and_stamp_runs_full_table_when_browser_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_browser_enabled(monkeypatch, False)
    filtered_target = toolset.target()

    _set_browser_enabled(monkeypatch, True)
    full_target = toolset.target()
    assert full_target != filtered_target

    payload = json.dumps(
        {
            "version": full_target,
            "target": full_target,
            "units": {
                "chrome-policy": "installed",
                "chrome-for-testing": "installed",
                "agent-browser": "installed",
                "gridcraft-cli": "current",
            },
        }
    )
    sandbox, runtime = _sandbox_double(
        serves_toolset=True,
        exec_result=ExecResult(stdout=payload, stderr="", exit_code=0),
    )
    stamp_stub = create_autospec(computer_db.stamp_computer_toolset_version, return_value=True)
    monkeypatch.setattr(computer_db, "stamp_computer_toolset_version", stamp_stub)

    outcome = await toolset.converge_and_stamp(runtime, _INTERNAL_SRC, "computer-1", "sb-1")
    assert outcome is toolset.Outcome.CURRENT
    stamp_stub.assert_awaited_once_with("computer-1", "sb-1", full_target)

    argv = _argv(runtime.exec_as_root.await_args.args[0])
    assert argv[-1] == "converge"
    assert "--exclude" not in argv

    # Enabling the browser treats a filtered-subset stamp as behind and re-converges.
    assert toolset.converge_soon(sandbox, "computer-1", full_target) is False
    run_stub = create_autospec(toolset.converge_and_stamp, return_value=toolset.Outcome.CURRENT)
    monkeypatch.setattr(toolset, "converge_and_stamp", run_stub)
    assert toolset.converge_soon(sandbox, "computer-1", filtered_target) is True
    await asyncio.gather(*toolset._CONVERGES, return_exceptions=True)


def test_cli_converge_installs_gridcraft_only_when_browser_off_and_full_table_when_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "toolset-root"
    table_path, exposed = _build_local_table(tmp_path)
    full_table = units.load(str(table_path))
    filtered_table = units.without(full_table, units.BROWSER_UNITS)
    assert filtered_table.version != full_table.version

    # 1. Browser off: only gridcraft-cli converges; browser units are skipped.
    _set_browser_enabled(monkeypatch, False)
    rc_off = cli.main(
        ["converge", "--root", str(root), "--units", str(table_path), *toolset._cli_args()]
    )
    assert rc_off == 0
    out_off = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out_off["units"] == {"gridcraft-cli": "installed"}
    assert out_off["version"] == out_off["target"] == filtered_table.version
    assert exposed["gridcraft-cli"].is_symlink()
    assert not exposed["agent-browser"].exists()
    assert not exposed["chrome-for-testing"].exists()
    assert not exposed["chrome-policy"].exists()

    # 2. Browser turned on: full table converges on the same machine without
    # refusing the same revision; gridcraft-cli stays current, browser units install.
    _set_browser_enabled(monkeypatch, True)
    rc_on = cli.main(
        ["converge", "--root", str(root), "--units", str(table_path), *toolset._cli_args()]
    )
    assert rc_on == 0
    out_on = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert "refused" not in out_on
    assert out_on["units"] == {
        "chrome-policy": "installed",
        "chrome-for-testing": "installed",
        "agent-browser": "installed",
        "gridcraft-cli": "current",
    }
    assert out_on["version"] == out_on["target"] == full_table.version
    for path in exposed.values():
        assert path.exists()


def test_cli_converge_preserves_installed_browser_units_when_browser_off_and_installs_gridcraft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "toolset-root"
    table_v2_path, exposed = _build_local_table(tmp_path)
    raw_v2 = json.loads(table_v2_path.read_text(encoding="utf-8"))

    # Rev 1: browser units + an extra unit that will be truly dropped in rev 2 (no gridcraft yet).
    retired_expose = tmp_path / "expose" / "legacy-tool.json"
    retired_content = {"legacy": True}
    retired_unit = {
        "name": "legacy-tool",
        "version": units.content_version({"content": retired_content}),
        "kind": "file",
        "content": retired_content,
        "file": "legacy-tool.json",
        "mode": "0644",
        "expose": [str(retired_expose)],
    }
    raw_v1 = {
        "schema": 1,
        "revision": 1,
        "units": [u for u in raw_v2["units"] if u["name"] != "gridcraft-cli"] + [retired_unit],
    }
    table_v1_path = tmp_path / "units-v1.json"
    table_v1_path.write_text(json.dumps(raw_v1), encoding="utf-8")

    # 1. Browser ON at rev 1: installs the three browser units (and legacy-tool).
    _set_browser_enabled(monkeypatch, True)
    rc_on = cli.main(
        ["converge", "--root", str(root), "--units", str(table_v1_path), *toolset._cli_args()]
    )
    assert rc_on == 0
    out_on = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out_on["units"] == {
        "chrome-policy": "installed",
        "chrome-for-testing": "installed",
        "agent-browser": "installed",
        "legacy-tool": "installed",
    }
    browser_names = ("chrome-policy", "chrome-for-testing", "agent-browser")
    before_links = {name: exposed[name].readlink() for name in browser_names}
    before_state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert retired_expose.is_symlink()
    assert not exposed["gridcraft-cli"].exists()

    # 2. Browser OFF at rev 2 (adds gridcraft-cli, drops legacy-tool, keeps browser units in table):
    #    --exclude skips browser units without uninstalling or touching their links;
    #    gridcraft-cli installs; truly dropped legacy-tool is retired.
    _set_browser_enabled(monkeypatch, False)
    filtered_v2 = units.without(units.load(str(table_v2_path)), units.BROWSER_UNITS)
    rc_off = cli.main(
        ["converge", "--root", str(root), "--units", str(table_v2_path), *toolset._cli_args()]
    )
    assert rc_off == 0
    out_off = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out_off["units"] == {"gridcraft-cli": "installed"}
    assert out_off["version"] == out_off["target"] == filtered_v2.version

    # gridcraft-cli is installed and exposed.
    assert exposed["gridcraft-cli"].is_symlink()
    assert exposed["gridcraft-cli"].exists()

    # All three browser units stay intact: expose links unchanged, folders kept, state preserved.
    after_state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    for name in browser_names:
        assert exposed[name].is_symlink()
        assert exposed[name].readlink() == before_links[name]
        assert exposed[name].exists()
        assert (root / name).is_dir()
        assert after_state["units"][name] == before_state["units"][name]
        assert after_state["exposed"][name] == before_state["exposed"][name]

    # Truly removed unit (legacy-tool) IS retired and cleaned up.
    assert not retired_expose.exists()
    assert not retired_expose.is_symlink()
    assert not (root / "legacy-tool").exists()
    assert "legacy-tool" not in after_state["units"]
    assert "legacy-tool" not in after_state["exposed"]
