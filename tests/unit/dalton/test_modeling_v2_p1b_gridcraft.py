"""Unit tests for Modeling v2 P1b: gridcraft-cli toolset delivery, preferred in-place editing,
and dual-engine cross-verification in model_check.py.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from typing import Any
from unittest.mock import create_autospec
import zipfile

from lxml import etree
import openpyxl
import pytest

from harness.core.sandbox.toolset_runtime import converge, units

REPO_ROOT = Path(__file__).resolve().parents[3]
MODEL_SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(MODEL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(MODEL_SCRIPTS_DIR))

import model_check  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_tar_gz(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _FakeHttpResponse(io.BytesIO):
    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)


def _inject_cached_values(xlsx_path: Path, values: dict[str, dict[str, str]]) -> None:
    """Populate OOXML ``<v>`` caches on formula cells so the workbook mimics a real Excel baseline."""
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {i.filename: zin.read(i.filename) for i in infos}
    wb_root = etree.fromstring(payload["xl/workbook.xml"], parser)
    rels_root = etree.fromstring(payload["xl/_rels/workbook.xml.rels"], parser)
    rid_to_target = {r.get("Id"): r.get("Target") for r in rels_root}
    for sh in wb_root.iter(f"{{{sml}}}sheet"):
        name = sh.get("name")
        if name not in values:
            continue
        rid = sh.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        target = (rid_to_target.get(rid, "") or "").lstrip("/")
        part = target if target.startswith("xl/") else f"xl/{target}"
        root = etree.fromstring(payload[part], parser)
        cell_map = values[name]
        for c_el in root.iter(f"{{{sml}}}c"):
            ref = (c_el.get("r") or "").upper()
            if ref in cell_map:
                v_el = c_el.find(f"{{{sml}}}v")
                if v_el is None:
                    v_el = etree.SubElement(c_el, f"{{{sml}}}v")
                v_el.text = cell_map[ref]
        payload[part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(xlsx_path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)


def _create_small_model(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - TEST"
    ws["A1"] = "RMB MM (FY ends Dec)"
    ws["E1"] = "2Q26"
    ws["F1"] = "3Q26"
    ws["G1"] = "4Q26E"
    ws["H1"] = "Notes"

    ws["A2"] = "Product Revenue"
    ws["E2"] = 100.0
    ws["F2"] = "=E2*1.1"
    ws["G2"] = "=F2*1.05"

    ws["A3"] = "Operating Income"
    ws["E3"] = 25.0
    ws["F3"] = "=F2*0.25"
    ws["G3"] = "=G2*0.25"

    cl = wb.create_sheet("README & Changelog")
    cl["A1"] = "Version"
    cl["B1"] = "Date"
    cl["C1"] = "Baseline"
    cl["D1"] = "Scope"
    cl["A2"] = "v01"
    cl["B2"] = "2026-12-01"
    cl["C2"] = "init"
    cl["D2"] = "Initial baseline"

    wb.save(path)
    _inject_cached_values(
        path,
        {"Model - TEST": {"F2": "110.0", "G2": "115.5", "F3": "27.5", "G3": "28.875"}},
    )
    return model_fingerprint.file_sha256(path)


def _write_matching_consensus(rdir: Path, cand: Path, sha: str) -> None:
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    (dump / "consensus-diff.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "ok",
                "ticker": "TEST",
                "model_path": str(cand),
                "model_sha256": sha,
                "items": [],
                "exceeds_count": 0,
                "missing_rationale_count": 0,
            }
        ),
        encoding="utf-8",
    )
    (dump / "consensus-diff.md").write_text(
        f"# Consensus Diff\n- sha256: `{sha}`\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1. Toolset tar_binary unit: parsing, platform selection, digest verification
# ---------------------------------------------------------------------------


def test_shipped_units_json_pins_gridcraft_cli_tar_binary() -> None:
    table = units.load()
    assert table.revision >= 2  # revision rises with every table change; this test pins gridcraft only
    by_name = {u["name"]: u for u in table.units}
    assert "gridcraft-cli" in by_name
    gc = by_name["gridcraft-cli"]
    assert gc["kind"] == "tar_binary"
    assert gc["version"] == "0.20.0"
    assert gc["member"] == "bin/gridcraft-cli"
    assert gc["file"] == "gridcraft-cli"
    assert gc["mode"] == "0755"
    assert gc["expose"] == ["/usr/local/bin/gridcraft-cli"]
    assert gc["platforms"] == {
        "linux-x64": {
            "url": "https://github.com/storytold/gridcraft/releases/download/v0.20.0/gridcraft-0.20.0-linux-x86_64.tar.gz",
            "sha256": "c990bb81168d50382ac5194b09cb93db4cd37a21ccd517c190f5557f57233165",
        },
        "linux-arm64": {
            "url": "https://github.com/storytold/gridcraft/releases/download/v0.20.0/gridcraft-0.20.0-linux-aarch64.tar.gz",
            "sha256": "34afda8d11522185d13c54e2ca9d6d7d28d54be5c1e1894ab90fd928c36bcf53",
        },
    }


@pytest.mark.parametrize(
    "bad_member",
    ["", "/bin/gridcraft-cli", "../bin/gridcraft-cli", "bin/../gridcraft-cli", ".", "..", 123],
)
def test_tar_binary_validation_rejects_bad_member_path(bad_member: Any) -> None:
    raw = {
        "schema": 1,
        "revision": 1,
        "units": [
            {
                "name": "gridcraft-cli",
                "version": "0.20.0",
                "kind": "tar_binary",
                "platforms": {
                    "linux-arm64": {
                        "url": "https://example.com/gridcraft.tar.gz",
                        "sha256": "0" * 64,
                    }
                },
                "member": bad_member,
                "file": "gridcraft-cli",
                "mode": "0755",
                "expose": ["/usr/local/bin/gridcraft-cli"],
            }
        ],
    }
    with pytest.raises(units.UnitsError, match="member"):
        units.validate(raw)


def test_tar_binary_validation_rejects_missing_member_field() -> None:
    raw = {
        "schema": 1,
        "revision": 1,
        "units": [
            {
                "name": "gridcraft-cli",
                "version": "0.20.0",
                "kind": "tar_binary",
                "platforms": {
                    "linux-arm64": {
                        "url": "https://example.com/gridcraft.tar.gz",
                        "sha256": "0" * 64,
                    }
                },
                "file": "gridcraft-cli",
                "mode": "0755",
                "expose": ["/usr/local/bin/gridcraft-cli"],
            }
        ],
    }
    with pytest.raises(units.UnitsError, match="missing member"):
        units.validate(raw)


@pytest.mark.parametrize("archive_member", ["bin/gridcraft-cli", "gridcraft-0.20.0-linux-aarch64/bin/gridcraft-cli"])
def test_tar_binary_converge_selects_platform_downloads_extracts_and_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archive_member: str,
) -> None:
    arm_binary = b"#!/bin/sh\necho arm64-gridcraft\n"
    x64_binary = b"#!/bin/sh\necho x64-gridcraft\n"
    arm_tar = _make_tar_gz({archive_member: arm_binary, "README.txt": b"readme"})
    x64_tar = _make_tar_gz({archive_member: x64_binary})

    arm_url = "https://example.test/gridcraft-0.20.0-linux-aarch64.tar.gz"
    x64_url = "https://example.test/gridcraft-0.20.0-linux-x86_64.tar.gz"
    payloads = {arm_url: arm_tar, x64_url: x64_tar}

    requested_urls: list[str] = []

    def _fake_urlopen(url: Any, *args: Any, **kwargs: Any) -> _FakeHttpResponse:
        url_s = str(url)
        requested_urls.append(url_s)
        return _FakeHttpResponse(payloads[url_s])

    urlopen_mock = create_autospec(converge.urllib.request.urlopen, side_effect=_fake_urlopen)
    platform_mock = create_autospec(converge.platform_name, return_value="linux-arm64")
    monkeypatch.setattr(converge.urllib.request, "urlopen", urlopen_mock)
    monkeypatch.setattr(converge, "platform_name", platform_mock)

    expose_bin = tmp_path / "usr" / "local" / "bin" / "gridcraft-cli"
    table = units.validate(
        {
            "schema": 1,
            "revision": 2,
            "units": [
                {
                    "name": "gridcraft-cli",
                    "version": "0.20.0",
                    "kind": "tar_binary",
                    "platforms": {
                        "linux-x64": {"url": x64_url, "sha256": hashlib.sha256(x64_tar).hexdigest()},
                        "linux-arm64": {"url": arm_url, "sha256": hashlib.sha256(arm_tar).hexdigest()},
                    },
                    "member": "bin/gridcraft-cli",
                    "file": "gridcraft-cli",
                    "mode": "0755",
                    "expose": [str(expose_bin)],
                }
            ],
        }
    )

    root = tmp_path / "toolset"
    ans1 = converge.converge(str(root), table)
    assert ans1.failures == {}
    assert ans1.units == {"gridcraft-cli": "installed"}
    assert ans1.version == table.version
    assert requested_urls == [arm_url]
    assert expose_bin.is_symlink()
    assert os.readlink(expose_bin) == str(root / "gridcraft-cli" / "current" / "gridcraft-cli")
    assert expose_bin.read_bytes() == arm_binary
    assert os.stat(expose_bin).st_mode & 0o777 == 0o755

    # Second converge is a no-op ("current") without re-downloading
    ans2 = converge.converge(str(root), table)
    assert ans2.failures == {}
    assert ans2.units == {"gridcraft-cli": "current"}
    assert requested_urls == [arm_url]


def test_tar_binary_converge_refuses_sha256_mismatch_missing_platform_and_missing_member(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good_tar = _make_tar_gz({"bin/gridcraft-cli": b"binary-bytes"})
    tampered_tar = _make_tar_gz({"bin/gridcraft-cli": b"tampered-bytes"})
    missing_member_tar = _make_tar_gz({"bin/other-tool": b"other"})

    url = "https://example.test/gridcraft.tar.gz"
    expose_bin = tmp_path / "usr" / "local" / "bin" / "gridcraft-cli"
    root = tmp_path / "toolset"

    def _make_table(sha: str, platforms: dict[str, dict[str, str]] | None = None) -> units.Table:
        return units.validate(
            {
                "schema": 1,
                "revision": 2,
                "units": [
                    {
                        "name": "gridcraft-cli",
                        "version": "0.20.0",
                        "kind": "tar_binary",
                        "platforms": platforms or {"linux-x64": {"url": url, "sha256": sha}},
                        "member": "bin/gridcraft-cli",
                        "file": "gridcraft-cli",
                        "mode": "0755",
                        "expose": [str(expose_bin)],
                    }
                ],
            }
        )

    # 1. Digest mismatch -> refused before extraction/link
    platform_mock = create_autospec(converge.platform_name, return_value="linux-x64")
    urlopen_mock = create_autospec(
        converge.urllib.request.urlopen, side_effect=lambda *a, **kw: _FakeHttpResponse(tampered_tar)
    )
    monkeypatch.setattr(converge, "platform_name", platform_mock)
    monkeypatch.setattr(converge.urllib.request, "urlopen", urlopen_mock)
    ans_bad_sha = converge.converge(str(root), _make_table(hashlib.sha256(good_tar).hexdigest()))
    assert ans_bad_sha.failures == {"gridcraft-cli": "digest"}
    assert ans_bad_sha.version is None
    assert not os.path.lexists(expose_bin)

    # 2. Unsupported platform -> failed:platform
    platform_mock.return_value = "darwin-arm64"
    ans_bad_plat = converge.converge(str(root), _make_table(hashlib.sha256(good_tar).hexdigest()))
    assert ans_bad_plat.failures == {"gridcraft-cli": "platform"}
    assert not os.path.lexists(expose_bin)

    # 3. Verified tarball missing target member -> failed:archive
    platform_mock.return_value = "linux-x64"
    urlopen_mock.side_effect = lambda *a, **kw: _FakeHttpResponse(missing_member_tar)
    ans_bad_member = converge.converge(str(root), _make_table(hashlib.sha256(missing_member_tar).hexdigest()))
    assert ans_bad_member.failures == {"gridcraft-cli": "archive"}
    assert not os.path.lexists(expose_bin)


# ---------------------------------------------------------------------------
# 2. model_edit.py: gridcraft-cli preferred path vs P0 openpyxl fallback path
# ---------------------------------------------------------------------------


def test_model_edit_switches_paths_and_produces_consistent_coord_map(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_ox = tmp_path / "ws_openpyxl"
    ws_gc = tmp_path / "ws_gridcraft"
    base_ox = ws_ox / "model" / "TEST-model-v01.xlsx"
    base_gc = ws_gc / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base_ox)
    _create_small_model(base_gc)

    plan = {
        "ops": [
            {"op": "insert_columns", "sheet": "Model - TEST", "at": "H", "count": 1},
        ],
        "added_period_cols": {"Model - TEST": ["H"]},
        "rollover_actual_cols": {"Model - TEST": ["F"]},
        "cell_edits": [
            {"sheet": "Model - TEST", "cell": "H1", "value": "1Q27E"},
            {"sheet": "Model - TEST", "cell": "F2", "value": 115.0, "note": "< 3Q26 6-K"},
            {"sheet": "Model - TEST", "cell": "H2", "value": "=G2*1.05"},
            {"sheet": "Model - TEST", "cell": "H3", "value": "=H2*0.25"},
        ],
        "changelog_entry": {
            "version": "v02",
            "date": "2026-12-06",
            "summary": "Rolled 3Q26 actuals and added 1Q27E",
        },
    }

    # --- Path A: gridcraft-cli absent -> P0 openpyxl path ---
    orig_which = shutil.which
    orig_gc_run = model_edit.run_gridcraft_script
    which_mock = create_autospec(orig_which, return_value=None)
    gc_mock = create_autospec(orig_gc_run)
    monkeypatch.setattr(model_edit.shutil, "which", which_mock)
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_mock)

    cm_ox_path = ws_ox / "research" / "r1" / "model_dump" / "coord_map.json"
    res_ox = model_edit.apply_edit_plan(
        baseline_path=base_ox,
        ticker="TEST",
        plan=plan,
        workspace_dir=ws_ox,
        coord_map_out=cm_ox_path,
        skip_recalc=True,
    )
    gc_mock.assert_not_called()
    cm_ox = json.loads(cm_ox_path.read_text(encoding="utf-8"))
    assert cm_ox["engine"] == "openpyxl"
    assert res_ox["coord_map"]["engine"] == "openpyxl"

    # --- Path B: gridcraft-cli present -> gridcraft path (mocked runner, no real binary) ---
    captured_commands: list[dict[str, Any]] = []
    captured_inputs: list[Path] = []

    def _fake_gridcraft_run(
        gridcraft_bin: str,
        input_path: Path,
        output_path: Path,
        commands: list[dict[str, Any]],
        *,
        timeout: int = 120,
    ) -> dict[str, Any]:
        assert gridcraft_bin == "/usr/local/bin/gridcraft-cli"
        captured_inputs.append(input_path)
        captured_commands.extend(commands)
        wb = openpyxl.load_workbook(input_path, data_only=False)
        try:
            # Structural insert_columns at H was already applied to donor_path by insert.py
            assert wb["Model - TEST"]["I1"].value == "Notes"
            for cmd in commands:
                assert cmd["command"] == "range.setValues"
                assert cmd["params"]["parse"] is False
                sh_part, coord_part = cmd["params"]["range"].rsplit("!", 1)
                wb[sh_part.strip("'")][coord_part].value = cmd["params"]["values"][0][0]
            wb.save(output_path)
        finally:
            wb.close()
        return {
            "returncode": 0,
            "stdout": "",
            "stderr": "warning: dropped 1 unsupported extension and partial dataBar conditional formatting\n",
            "warnings": ["warning: dropped 1 unsupported extension and partial dataBar conditional formatting"],
        }

    which_mock.return_value = "/usr/local/bin/gridcraft-cli"
    gc_mock.side_effect = _fake_gridcraft_run

    cm_gc_path = ws_gc / "research" / "r1" / "model_dump" / "coord_map.json"
    res_gc = model_edit.apply_edit_plan(
        baseline_path=base_gc,
        ticker="TEST",
        plan=plan,
        workspace_dir=ws_gc,
        coord_map_out=cm_gc_path,
        skip_recalc=True,
    )
    gc_mock.assert_called_once()
    assert len(captured_inputs) == 1
    assert captured_inputs[0] != base_gc
    cm_gc = json.loads(cm_gc_path.read_text(encoding="utf-8"))
    assert cm_gc["engine"] == "gridcraft"
    assert res_gc["coord_map"]["engine"] == "gridcraft"

    # Verify JSONL command sequence emitted to gridcraft-cli: cell writes ONLY (no structural ops)
    cmd_names = [c["command"] for c in captured_commands]
    assert cmd_names
    assert set(cmd_names) == {"range.setValues"}
    assert any(
        c["command"] == "range.setValues"
        and c["params"]["range"] == "'Model - TEST'!H2"
        and c["params"]["values"] == [["=G2*1.05"]]
        and c["params"]["parse"] is False
        for c in captured_commands
    )
    assert any(
        c["command"] == "range.setValues"
        and c["params"]["range"] == "'Model - TEST'!F2"
        and c["params"]["values"] == [[115.0]]
        and c["params"]["parse"] is False
        for c in captured_commands
    )

    # Verify coord_map.json schema & tracking parity across both engines
    assert set(cm_ox.keys()) <= set(cm_gc.keys())
    for shared_key in (
        "schema_version",
        "ticker",
        "ops",
        "touched_cells",
        "touched_formula_cells",
        "added_period_cols",
        "rollover_actual_cols",
        "rollover_actual_cells",
        "recast_actual_cells",
        "added_rows",
        "consensus_snapshot_cells",
        "source_notes",
        "mode",
        "from_default_template",
        "donor_cache_restored",
    ):
        assert cm_gc[shared_key] == cm_ox[shared_key], f"mismatch on coord_map[{shared_key!r}]"
    assert cm_gc["gridcraft_warnings"] == [
        "warning: dropped 1 unsupported extension and partial dataBar conditional formatting"
    ]


def test_model_edit_falls_back_to_openpyxl_when_gridcraft_cli_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_fb"
    base = ws / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base)

    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    gc_fail = create_autospec(
        model_edit.run_gridcraft_script,
        return_value={"returncode": 1, "stdout": "", "stderr": "unsupported workbook feature", "warnings": []},
    )
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_fail)

    cm_path = ws / "research" / "r1" / "model_dump" / "coord_map.json"
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="TEST",
        plan={"cell_edits": [{"sheet": "Model - TEST", "cell": "F2", "value": 120.0}]},
        workspace_dir=ws,
        coord_map_out=cm_path,
        skip_recalc=True,
    )
    gc_fail.assert_called_once()
    assert res["coord_map"]["engine"] == "openpyxl"
    wb = openpyxl.load_workbook(res["candidate_path"], data_only=False)
    try:
        assert wb["Model - TEST"]["F2"].value == 120.0
    finally:
        wb.close()


# ---------------------------------------------------------------------------
# 3. model_check.py: independent_verify true/false & dropped CF notices
# ---------------------------------------------------------------------------


def test_model_check_independent_verify_false_without_gridcraft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_no_gc"
    rdir = ws / "research" / "2026-12-06-model-TEST"
    cand = ws / "model" / "TEST-model-v01.xlsx"
    sha = _create_small_model(cand)
    _write_matching_consensus(rdir, cand, sha)

    monkeypatch.setattr(model_edit.shutil, "which", create_autospec(shutil.which, return_value=None))

    res = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand,
        baseline_path=cand,
        run_id="run-no-gc",
    )
    assert res["independent_verify"] is False
    assert res["calc_engine"] == "libreoffice"
    assert res["ledger"]["independent_verify"] is False
    assert res["ledger"]["calc_engine"] == "libreoffice"
    check_md = Path(res["check_md_path"]).read_text(encoding="utf-8")
    assert "本轮复算只用一个引擎" in check_md
    assert "independent_verify: false" in check_md


def test_model_check_independent_verify_true_and_reports_dropped_cf_warnings_non_actionable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_with_gc"
    rdir = ws / "research" / "2026-12-06-model-TEST"
    cand = ws / "model" / "TEST-model-v01.xlsx"
    sha = _create_small_model(cand)
    _write_matching_consensus(rdir, cand, sha)

    cm_path = rdir / "model_dump" / "coord_map.json"
    cm_path.write_text(
        json.dumps(
            {
                "engine": "gridcraft",
                "baseline_path": str(cand),
                "baseline_sha256": sha,
                "candidate_sha256": sha,
                "ops": [],
                "touched_cells": {},
                "touched_formula_cells": {},
                "recalc_result": {"status": "success", "engine": "libreoffice"},
                "gridcraft_warnings": ["dropped 1 unsupported extension on open"],
            }
        ),
        encoding="utf-8",
    )

    gc_json = json.dumps(
        {
            "schema": "gridcraft-check/1",
            "tolerance": 1e-9,
            "files": [
                {
                    "path": str(cand),
                    "opened": True,
                    "calc": {
                        "formulaCells": 57200,
                        "checked": 57173,
                        "matched": 57173,
                        "mismatched": 0,
                        "noOracle": 27,
                        "volatile": 0,
                        "functions": [
                            {"name": "SUM", "checked": 12000, "mismatched": 0, "primary": 0},
                            {"name": "IF", "checked": 4500, "mismatched": 0, "primary": 0},
                        ],
                        "mismatches": [],
                    },
                    "warnings": ["partial dataBar conditional formatting skipped"],
                }
            ],
            "totals": {
                "files": 1,
                "opened": 1,
                "formulaCells": 57200,
                "checked": 57173,
                "matched": 57173,
                "mismatched": 0,
                "noOracle": 27,
                "volatile": 0,
            },
        }
    )
    fake_proc = subprocess.CompletedProcess(
        args=["/usr/local/bin/gridcraft-cli", "check", str(cand), "--json", "--max-report", "100000"],
        returncode=0,
        stdout=gc_json,
        stderr="warning: dropped 1 unsupported extension (x14 dataBar)\n",
    )
    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    run_mock = create_autospec(subprocess.run, return_value=fake_proc)
    monkeypatch.setattr(model_check.subprocess, "run", run_mock)

    res = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand,
        baseline_path=cand,
        coord_map_path=cm_path,
        run_id="run-with-gc",
    )
    run_mock.assert_called_once()
    called_argv = run_mock.call_args.args[0]
    assert called_argv == [
        "/usr/local/bin/gridcraft-cli",
        "check",
        str(cand),
        "--json",
        "--max-report",
        "100000",
    ]
    assert res["independent_verify"] is True
    assert res["calc_engine"] == "libreoffice+gridcraft"
    assert res["ledger"]["independent_verify"] is True
    assert res["ledger"]["calc_engine"] == "libreoffice+gridcraft"
    assert res["counts"]["actionable"] == 0

    check_md = Path(res["check_md_path"]).read_text(encoding="utf-8")
    assert "independent_verify: true" in check_md
    assert "checked=57173" in check_md
    assert "## 可选提示（不产生 actionable）" in check_md
    assert "dataBar" in check_md
    assert "unsupported extension" in check_md


def test_model_check_keeps_independent_verify_false_when_libreoffice_recalc_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_lo_fail"
    rdir = ws / "research" / "2026-12-06-model-TEST"
    cand = ws / "model" / "TEST-model-v01.xlsx"
    sha = _create_small_model(cand)
    _write_matching_consensus(rdir, cand, sha)

    cm_path = rdir / "model_dump" / "coord_map.json"
    cm_path.write_text(
        json.dumps(
            {
                "engine": "gridcraft",
                "baseline_path": str(cand),
                "baseline_sha256": sha,
                "candidate_sha256": sha,
                "ops": [],
                "touched_cells": {},
                "recalc_result": {"status": "recalc_failed", "reason": "timeout"},
            }
        ),
        encoding="utf-8",
    )
    fake_proc = subprocess.CompletedProcess(
        args=["/usr/local/bin/gridcraft-cli", "check", str(cand), "--json"],
        returncode=0,
        stdout=json.dumps(
            {
                "schema": "gridcraft-check/1",
                "tolerance": 1e-9,
                "files": [
                    {
                        "path": str(cand),
                        "opened": True,
                        "calc": {
                            "formulaCells": 4,
                            "checked": 4,
                            "matched": 4,
                            "mismatched": 0,
                            "noOracle": 0,
                            "volatile": 0,
                            "functions": [],
                            "mismatches": [],
                        },
                    }
                ],
                "totals": {"files": 1, "opened": 1, "formulaCells": 4, "checked": 4, "matched": 4, "mismatched": 0},
            }
        ),
        stderr="",
    )
    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    monkeypatch.setattr(model_check.subprocess, "run", create_autospec(subprocess.run, return_value=fake_proc))

    res = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand,
        baseline_path=cand,
        coord_map_path=cm_path,
        run_id="run-lo-fail",
    )
    assert res["independent_verify"] is False
    assert res["ledger"]["independent_verify"] is False


def test_model_check_classifies_gridcraft_mismatches_by_round_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_mm"
    rdir = ws / "research" / "2026-12-06-model-TEST"
    base = ws / "model" / "TEST-model-v00.xlsx"
    base_sha = _create_small_model(base)
    cand = ws / "model" / "TEST-model-v01.xlsx"
    _create_small_model(cand)
    wb_c = openpyxl.load_workbook(cand, data_only=False)
    wb_c["Model - TEST"]["G2"] = "=F2*1.06"
    wb_c["README & Changelog"]["A3"] = "v02"
    wb_c["README & Changelog"]["D3"] = "Updated 4Q26E growth"
    wb_c.save(cand)
    wb_c.close()
    _inject_cached_values(
        cand,
        {"Model - TEST": {"F2": "110.0", "G2": "116.6", "F3": "27.5", "G3": "29.15"}},
    )
    sha = model_fingerprint.file_sha256(cand)
    _write_matching_consensus(rdir, cand, sha)

    cm_path = rdir / "model_dump" / "coord_map.json"
    cm_path.write_text(
        json.dumps(
            {
                "engine": "gridcraft",
                "baseline_path": str(base),
                "baseline_sha256": base_sha,
                "candidate_sha256": sha,
                "ops": [],
                "touched_cells": {"Model - TEST": ["G2"]},
                "touched_formula_cells": {"Model - TEST": ["G2"]},
                "recalc_result": {"status": "success", "engine": "libreoffice"},
            }
        ),
        encoding="utf-8",
    )
    fake_proc = subprocess.CompletedProcess(
        args=["/usr/local/bin/gridcraft-cli", "check", str(cand), "--json"],
        returncode=1,
        stdout=json.dumps(
            {
                "schema": "gridcraft-check/1",
                "tolerance": 1e-9,
                "files": [
                    {
                        "path": str(cand),
                        "opened": True,
                        "calc": {
                            "formulaCells": 4,
                            "checked": 4,
                            "matched": 2,
                            "mismatched": 2,
                            "noOracle": 0,
                            "volatile": 0,
                            "functions": [
                                {"name": "MULTIPLY", "checked": 4, "mismatched": 2, "primary": 2},
                            ],
                            "mismatches": [
                                {
                                    "cell": "'Model - TEST'!G2",
                                    "formula": "=F2*1.05",
                                    "expected": 120.0,
                                    "actual": 130.0,
                                    "kind": "numeric",
                                    "functions": [],
                                    "primary": True,
                                },
                                {
                                    "cell": "Model - TEST!F3",
                                    "formula": "=F2*0.25",
                                    "expected": 25.0,
                                    "actual": 27.5,
                                    "kind": "numeric",
                                    "functions": [],
                                    "primary": False,
                                },
                            ],
                        },
                    }
                ],
                "totals": {
                    "files": 1,
                    "opened": 1,
                    "formulaCells": 4,
                    "checked": 4,
                    "matched": 2,
                    "mismatched": 2,
                },
            }
        ),
        stderr="",
    )
    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    monkeypatch.setattr(model_check.subprocess, "run", create_autospec(subprocess.run, return_value=fake_proc))

    res = model_check.run_checks(
        candidate_path=cand,
        ticker="TEST",
        baseline_path=base,
        coord_map=json.loads(cm_path.read_text(encoding="utf-8")),
    )
    assert res["independent_verify"] is True
    c13_findings = [f for f in res["findings"] if f["check_id"] == "C13"]
    by_cell = {(f["sheet"], f["cell"]): f["severity_class"] for f in c13_findings}
    assert by_cell[("Model - TEST", "G2")] == "actionable"
    assert by_cell[("Model - TEST", "F3")] == "baseline_legacy"


# ---------------------------------------------------------------------------
# 4. Lane 239 R3: raw value parity, untouched formula restoration, % magnitude check
# ---------------------------------------------------------------------------


def test_gridcraft_commands_use_range_set_values_parse_false_with_raw_types() -> None:
    cmds = model_edit._build_gridcraft_commands(
        cell_writes=[
            ("Model - BABA", "BV159", -2.2),
            ("Model - BABA", "BV160", 0),
            ("Model - BABA", "BV161", True),
            ("Model - BABA", "BV162", None),
            ("Model - BABA", "BV163", "=SUM(A1:A5)"),
            ("Model - BABA", "BV164", "2026-12-06"),
            ("Model - BABA", "BV165", "-2.2"),
        ],
    )
    assert all(c["command"] == "range.setValues" for c in cmds)
    assert all(c["params"]["parse"] is False for c in cmds)
    by_range = {c["params"]["range"]: c["params"]["values"] for c in cmds}
    assert by_range["'Model - BABA'!BV159"] == [[-2.2]]
    assert type(by_range["'Model - BABA'!BV159"][0][0]) is float
    assert by_range["'Model - BABA'!BV160"] == [[0]]
    assert type(by_range["'Model - BABA'!BV160"][0][0]) is int
    assert by_range["'Model - BABA'!BV161"] == [[True]]
    assert type(by_range["'Model - BABA'!BV161"][0][0]) is bool
    assert by_range["'Model - BABA'!BV162"] == [[None]]
    assert by_range["'Model - BABA'!BV163"] == [["=SUM(A1:A5)"]]
    assert by_range["'Model - BABA'!BV164"] == [["2026-12-06"]]
    assert by_range["'Model - BABA'!BV165"] == [["-2.2"]]


def test_gridcraft_and_openpyxl_write_identical_raw_value_and_restore_untouched_plugin_formulas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _build_baba_like_base(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Model - BABA"
        ws["A1"] = "RMB MM"
        ws["E1"] = "2Q26"
        ws["F1"] = "3Q26"
        ws["G1"] = "4Q26E"
        ws["I1"] = "Notes"

        ws["A2"] = "EBITA Margin"
        ws["E2"] = 0.12
        ws["E2"].number_format = "0.0%"
        ws["F2"] = 0.10
        ws["F2"].number_format = "0.0%"
        ws["G2"] = 0.08
        ws["G2"].number_format = "0.0%"

        # Untouched plugin formula (will shift from J3 -> K3 after insert_columns at H)
        ws["A3"] = "BQL Comp Sales"
        ws["J3"] = '=_xll.BQL($A$272, "IS_COMP_SALES/1M", "FA_PERIOD_REFERENCE=2025")'
        # Untouched regular formula whose text will be altered beyond case/whitespace by gridcraft
        ws["A4"] = "Check Sum"
        ws["G4"] = "=SUM(E2:F2)"

        cl = wb.create_sheet("README & Changelog")
        cl["A1"] = "Version"
        cl["B1"] = "Date"
        cl["C1"] = "Baseline"
        cl["D1"] = "Scope"
        cl["A2"] = "v01"
        cl["B2"] = "2026-12-01"
        cl["C2"] = "init"
        cl["D2"] = "Initial"
        wb.save(path)
        _inject_cached_values(
            path,
            {"Model - BABA": {"J3": "98765.4", "G4": "0.22"}},
        )

    ws_ox = tmp_path / "ws_ox"
    ws_gc = tmp_path / "ws_gc"
    base_ox = ws_ox / "model" / "BABA-model-v01.xlsx"
    base_gc = ws_gc / "model" / "BABA-model-v01.xlsx"
    _build_baba_like_base(base_ox)
    _build_baba_like_base(base_gc)

    plan_base = {
        "ops": [{"op": "insert_columns", "sheet": "Model - BABA", "at": "H", "count": 1}],
        "added_period_cols": {"Model - BABA": ["H"]},
        "cell_edits": [
            {"sheet": "Model - BABA", "cell": "H1", "value": "1Q27E"},
            {
                "sheet": "Model - BABA",
                "cell": "G2",
                "value": -2.2,
                "style_role": "driver_assumption",
                "is_percent": True,
            },
        ],
        "changelog_entry": {
            "version": "v02",
            "date": "2026-12-06",
            "summary": "Update forecast margin",
        },
    }

    # --- Openpyxl path ---
    plan_ox = {**plan_base, "edit_engine": "openpyxl"}
    cm_ox_path = ws_ox / "research" / "r1" / "model_dump" / "coord_map.json"
    res_ox = model_edit.apply_edit_plan(
        baseline_path=base_ox,
        ticker="BABA",
        plan=plan_ox,
        workspace_dir=ws_ox,
        coord_map_out=cm_ox_path,
        skip_recalc=True,
    )

    # --- Gridcraft path (mocked runner simulates range.setValues raw writes + formula AST rewrites) ---
    captured: list[dict[str, Any]] = []

    def _fake_gc(
        gridcraft_bin: str,
        input_path: Path,
        output_path: Path,
        commands: list[dict[str, Any]],
        *,
        timeout: int = 120,
    ) -> dict[str, Any]:
        assert input_path != base_gc
        captured.extend(commands)
        wb = openpyxl.load_workbook(input_path, data_only=False)
        try:
            ws = wb["Model - BABA"]
            # insert.py already inserted H on donor_path, shifting J3 -> K3 before gridcraft runs
            assert ws["K3"].value == '=_xll.BQL($A$272, "IS_COMP_SALES/1M", "FA_PERIOD_REFERENCE=2025")'
            # Execute range.setValues commands verbatim (raw typed values, parse=False)
            for cmd in commands:
                assert cmd["command"] == "range.setValues"
                assert cmd["params"]["parse"] is False
                rng = cmd["params"]["range"]
                sh_part, coord_part = rng.rsplit("!", 1)
                sh_name = sh_part.strip("'")
                wb[sh_name][coord_part].value = cmd["params"]["values"][0][0]
            # Simulate gridcraft AST re-serialization of untouched formulas:
            # 1) Case + whitespace only rewrite on shifted plugin formula K3
            ws["K3"].value = '=_XLL.BQL($A$272,"IS_COMP_SALES/1M","FA_PERIOD_REFERENCE=2025")'
            # 2) Structural/syntax rewrite beyond case/whitespace on untouched G4
            ws["G4"].value = "=SUM(E2,F2)"
            wb.save(output_path)
        finally:
            wb.close()
        return {"returncode": 0, "stdout": "", "stderr": "", "warnings": []}

    which_mock = create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    monkeypatch.setattr(model_edit.shutil, "which", which_mock)
    monkeypatch.setattr(
        model_edit, "run_gridcraft_script", create_autospec(model_edit.run_gridcraft_script, side_effect=_fake_gc)
    )

    cm_gc_path = ws_gc / "research" / "r1" / "model_dump" / "coord_map.json"
    res_gc = model_edit.apply_edit_plan(
        baseline_path=base_gc,
        ticker="BABA",
        plan=plan_base,
        workspace_dir=ws_gc,
        coord_map_out=cm_gc_path,
        skip_recalc=True,
    )

    wb_ox = openpyxl.load_workbook(res_ox["candidate_path"], data_only=False)
    wb_gc = openpyxl.load_workbook(res_gc["candidate_path"], data_only=False)
    wb_gc_vals = openpyxl.load_workbook(res_gc["candidate_path"], data_only=True)
    try:
        # 1. Raw numeric value parity on percent-formatted cell G2 (-2.2, NOT -0.022)
        assert wb_ox["Model - BABA"]["G2"].value == -2.2
        assert wb_gc["Model - BABA"]["G2"].value == -2.2
        assert wb_gc["Model - BABA"]["G2"].number_format == wb_ox["Model - BABA"]["G2"].number_format

        # 2a. Shifted untouched plugin formula K3 restored verbatim to baseline text + donor cache kept
        expected_bql = '=_xll.BQL($A$272, "IS_COMP_SALES/1M", "FA_PERIOD_REFERENCE=2025")'
        assert wb_ox["Model - BABA"]["K3"].value == expected_bql
        assert wb_gc["Model - BABA"]["K3"].value == expected_bql
        assert wb_gc_vals["Model - BABA"]["K3"].value == pytest.approx(98765.4)

        # 2b. Non-case/non-ws rewrite on G4 is NOT overwritten, recorded in gridcraft_warnings (L14)
        assert wb_gc["Model - BABA"]["G4"].value == "=SUM(E2,F2)"
    finally:
        wb_ox.close()
        wb_gc.close()
        wb_gc_vals.close()

    cm_gc = json.loads(cm_gc_path.read_text(encoding="utf-8"))
    gc_warns = cm_gc.get("gridcraft_warnings") or []
    assert any("Model - BABA!G4" in w and "SUM(E2:F2)" in w and "SUM(E2,F2)" in w for w in gc_warns)
    assert not any("K3" in w for w in gc_warns)

    # Verify model_check surfaces G4 diff as non-actionable L14 notice AND G2 (-2.2 in %) as advisory notice (not actionable)
    which_mock.return_value = None
    chk = model_check.run_checks(
        candidate_path=res_gc["candidate_path"],
        ticker="BABA",
        baseline_path=base_gc,
        coord_map=cm_gc,
    )
    assert any("Model - BABA!G4" in n for n in chk["optional_notices"])
    pct_actionable = [
        f
        for f in chk["findings"]
        if f["severity_class"] == "actionable"
        and f.get("sheet") == "Model - BABA"
        and f.get("cell") == "G2"
    ]
    assert pct_actionable == []
    pct_notices = [
        n
        for n in chk["optional_notices"]
        if "Model - BABA!G2" in n and "请核对单位：百分比格式单元格的值显示为 -220.0%（原值 -2.2）" in n
    ]
    assert len(pct_notices) == 1


def test_model_check_percent_magnitude_rule_scope_and_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(model_edit.shutil, "which", create_autospec(shutil.which, return_value=None))

    ws = tmp_path / "ws_pct"
    rdir = ws / "research" / "2026-12-06-model-TEST"
    base = ws / "model" / "TEST-model-v01.xlsx"
    cand = ws / "model" / "TEST-model-v02.xlsx"
    base.parent.mkdir(parents=True, exist_ok=True)

    def _make_wb(path: Path, *, touched_bad: float, touched_ok: float, touched_edge: float) -> None:
        wb = openpyxl.Workbook()
        ws_s = wb.active
        ws_s.title = "Model - TEST"
        ws_s["A1"] = "RMB MM (FY ends Dec)"
        ws_s["E1"] = "2Q26"
        ws_s["F1"] = "3Q26"
        ws_s["G1"] = "4Q26E"

        # Row 2: untouched baseline percent cell with -2.2 (must NOT trigger!)
        ws_s["A2"] = "Legacy Margin"
        ws_s["E2"] = -2.2
        ws_s["E2"].number_format = "0.0%"

        # Row 3: touched percent driver with -2.2 (MUST emit advisory notice, NOT actionable, displays -220.0%)
        ws_s["A3"] = "Adj EBITA Margin"
        ws_s["E3"] = 0.05
        ws_s["E3"].number_format = "0.0%"
        ws_s["G3"] = touched_bad
        ws_s["G3"].number_format = "0.0%"

        # Row 4: touched percent driver with -0.022 (valid decimal, must NOT trigger)
        ws_s["A4"] = "Valid Margin"
        ws_s["G4"] = touched_ok
        ws_s["G4"].number_format = "0.0%"

        # Row 5: touched percent driver at exact boundary 1.5 (150%, abs(val) > 1.5 is False -> must NOT trigger)
        ws_s["A5"] = "Edge Margin"
        ws_s["G5"] = touched_edge
        ws_s["G5"].number_format = "0%"

        # Row 6: touched percent FORMULA evaluating to 2.5 (250%, formula not input -> must NOT trigger)
        ws_s["A6"] = "Growth Formula"
        ws_s["G6"] = "=2.5"
        ws_s["G6"].number_format = "0.0%"

        # Row 7: touched non-percent numeric input 3747 (must NOT trigger)
        ws_s["A7"] = "Revenue"
        ws_s["G7"] = 3747.0
        ws_s["G7"].number_format = "#,##0"

        cl = wb.create_sheet("README & Changelog")
        cl["A1"] = "Version"
        cl["A2"] = "v01"
        if path == cand:
            cl["A3"] = "v02"
        wb.save(path)
        _inject_cached_values(path, {"Model - TEST": {"G6": "2.5"}})

    _make_wb(base, touched_bad=0.05, touched_ok=0.05, touched_edge=0.5)
    _make_wb(cand, touched_bad=-2.2, touched_ok=-0.022, touched_edge=1.5)
    cand_sha = model_fingerprint.file_sha256(cand)
    _write_matching_consensus(rdir, cand, cand_sha)

    cm_path = rdir / "model_dump" / "coord_map.json"
    cm_path.write_text(
        json.dumps(
            {
                "ops": [],
                "touched_cells": {"Model - TEST": ["G3", "G4", "G5", "G6", "G7"]},
                "touched_formula_cells": {"Model - TEST": ["G6"]},
            }
        ),
        encoding="utf-8",
    )
    res = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand,
        baseline_path=base,
        coord_map_path=cm_path,
        run_id="run-pct-advisory",
    )
    # Must NOT be actionable in findings
    pct_findings = [f for f in res["findings"] if "请核对单位" in f["message"] or "百分比格式" in f["message"]]
    assert pct_findings == []

    # Must appear in optional_notices (only G3; E2/G4/G5/G6/G7 excluded)
    pct_notices = [n for n in res["optional_notices"] if "请核对单位：" in n]
    assert len(pct_notices) == 1
    assert "Model - TEST!G3" in pct_notices[0]
    assert "请核对单位：百分比格式单元格的值显示为 -220.0%（原值 -2.2）" in pct_notices[0]

    # Must appear in model-check.md under 可选提示 AND in model-review-pack.md for independent reviewer
    check_md = Path(res["check_md_path"]).read_text(encoding="utf-8")
    assert "## 可选提示（不产生 actionable）" in check_md
    assert "请核对单位：百分比格式单元格的值显示为 -220.0%（原值 -2.2）" in check_md
    review_pack = Path(res["review_pack_path"]).read_text(encoding="utf-8")
    assert "Model - TEST!G3" in review_pack
    assert "请核对单位：百分比格式单元格的值显示为 -220.0%（原值 -2.2）" in review_pack

    # format-spec.md keeps the decimal guidance note
    fmt_spec = (REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "references" / "format-spec.md").read_text(
        encoding="utf-8"
    )
    assert "百分比单元格写小数（-2.2% 写 -0.022）" in fmt_spec


# ---------------------------------------------------------------------------
# 5. Lane 239 R4: v0.20.0 gridcraft check schema, hash-bound verify, style parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name,payload",
    [
        (
            "not_opened",
            {
                "schema": "gridcraft-check/1",
                "tolerance": 1e-9,
                "files": [
                    {
                        "path": "TEST-model-v01.xlsx",
                        "opened": False,
                        "openError": "unsupported zip entry",
                    }
                ],
                "totals": {"files": 1, "opened": 0, "formulaCells": 0, "checked": 0, "matched": 0, "mismatched": 0},
            },
        ),
        (
            "opened_zero_checked",
            {
                "schema": "gridcraft-check/1",
                "tolerance": 1e-9,
                "files": [
                    {
                        "path": "TEST-model-v01.xlsx",
                        "opened": True,
                        "calc": {
                            "formulaCells": 4,
                            "checked": 0,
                            "matched": 0,
                            "mismatched": 0,
                            "noOracle": 4,
                            "volatile": 0,
                            "functions": [],
                            "mismatches": [],
                        },
                    }
                ],
                "totals": {"files": 1, "opened": 1, "formulaCells": 4, "checked": 0, "matched": 0, "mismatched": 0},
            },
        ),
    ],
)
def test_model_check_v020_requires_opened_and_checked_gt_zero_for_independent_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    payload: dict[str, Any],
) -> None:
    ws = tmp_path / f"ws_{case_name}"
    rdir = ws / "research" / "2026-12-06-model-TEST"
    cand = ws / "model" / "TEST-model-v01.xlsx"
    sha = _create_small_model(cand)
    _write_matching_consensus(rdir, cand, sha)

    fake_proc = subprocess.CompletedProcess(
        args=["/usr/local/bin/gridcraft-cli", "check", str(cand), "--json"],
        returncode=0,
        stdout=json.dumps(payload),
        stderr="",
    )
    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    monkeypatch.setattr(model_check.subprocess, "run", create_autospec(subprocess.run, return_value=fake_proc))

    res = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand,
        baseline_path=cand,
        run_id=f"run-{case_name}",
    )
    assert res["independent_verify"] is False
    assert res["calc_engine"] == "libreoffice"
    assert res["ledger"]["independent_verify"] is False
    assert res["ledger"]["calc_engine"] == "libreoffice"
    assert res["ledger"]["independent_verify_by_sha256"][sha.lower()] is False


def test_model_check_independent_verify_bound_to_candidate_sha_in_same_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_sha_bound"
    rdir = ws / "research" / "2026-12-06-model-TEST"
    cand_v1 = ws / "model" / "TEST-model-v01.xlsx"
    cand_v2 = ws / "model" / "TEST-model-v02.xlsx"
    sha_v1 = _create_small_model(cand_v1)
    _create_small_model(cand_v2)
    # Mutate cand_v2 so it has a distinct SHA-256 within the same workflow run
    wb_v2 = openpyxl.load_workbook(cand_v2, data_only=False)
    try:
        wb_v2["Model - TEST"]["E2"] = 105.0
        wb_v2.save(cand_v2)
    finally:
        wb_v2.close()
    sha_v2 = model_fingerprint.file_sha256(cand_v2)
    assert sha_v1 != sha_v2
    _write_matching_consensus(rdir, cand_v1, sha_v1)

    gc_v1_payload = {
        "schema": "gridcraft-check/1",
        "tolerance": 1e-9,
        "files": [
            {
                "path": str(cand_v1),
                "opened": True,
                "calc": {
                    "formulaCells": 4,
                    "checked": 4,
                    "matched": 4,
                    "mismatched": 0,
                    "noOracle": 0,
                    "volatile": 0,
                    "functions": [{"name": "SUM", "checked": 2, "mismatched": 0, "primary": 0}],
                    "mismatches": [],
                },
            }
        ],
        "totals": {"files": 1, "opened": 1, "formulaCells": 4, "checked": 4, "matched": 4, "mismatched": 0},
    }
    fake_proc = subprocess.CompletedProcess(
        args=["/usr/local/bin/gridcraft-cli", "check", str(cand_v1), "--json"],
        returncode=0,
        stdout=json.dumps(gc_v1_payload),
        stderr="",
    )
    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    monkeypatch.setattr(model_check.subprocess, "run", create_autospec(subprocess.run, return_value=fake_proc))

    # Round 1: cand_v1 verified with gridcraft -> independent_verify=True
    res1 = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand_v1,
        baseline_path=cand_v1,
        run_id="run-same-42",
    )
    assert res1["ledger"]["independent_verify"] is True
    assert res1["ledger"]["calc_engine"] == "libreoffice+gridcraft"
    assert res1["ledger"]["independent_verify_by_sha256"] == {sha_v1.lower(): True}

    # Same candidate cand_v1 hits fallback on later stage (e.g. review timeout): check already matched sha_v1
    fb_same = model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand_v1,
        failed_stages=["review"],
        run_id="run-same-42",
    )
    assert fb_same["ledger"]["independent_verify"] is True
    assert fb_same["ledger"]["calc_engine"] == "libreoffice+gridcraft"

    # New candidate cand_v2 in the SAME run falls back before check completes:
    # MUST NOT inherit cand_v1's independent_verify=True!
    fb_new = model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand_v2,
        failed_stages=["check"],
        run_id="run-same-42",
    )
    assert fb_new["ledger"]["final_model_sha256"] == sha_v2
    assert fb_new["ledger"]["independent_verify"] is False
    assert fb_new["ledger"]["calc_engine"] == "libreoffice"
    assert fb_new["ledger"]["independent_verify_by_sha256"] == {
        sha_v1.lower(): True,
        sha_v2.lower(): False,
    }


def test_model_edit_style_parity_copy_style_from_and_source_note_across_engines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _build_styled_base(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Model - TEST"
        ws["A1"] = "RMB MM (FY ends Dec)"
        ws["E1"] = "2Q26"
        ws["F1"] = "3Q26"
        ws["G1"] = "4Q26E"
        ws["H1"] = "Notes"

        ws["A2"] = "Product Revenue"
        ws["E2"] = 100.0
        ws["F2"] = 110.0
        ws["G2"] = "=F2*1.05"

        ws["A3"] = "Margin"
        ws["E3"] = 0.25
        ws["F3"] = 0.26
        ws["G3"] = 0.27

        # Distinct styles on column G and row 2 so copy_style_from is unmistakable
        model_edit.model_style.apply_cell_style(ws["G1"], "header")
        model_edit.model_style.apply_cell_style(ws["G2"], "formula", is_total=True, number_format="#,##0.0")
        model_edit.model_style.apply_cell_style(ws["G3"], "driver_assumption", is_percent=True)
        ws.column_dimensions["G"].width = 16.5
        ws.row_dimensions[2].height = 22.0

        cl = wb.create_sheet("README & Changelog")
        cl["A1"] = "Version"
        cl["B1"] = "Date"
        cl["C1"] = "Baseline"
        cl["D1"] = "Scope"
        cl["A2"] = "v01"
        cl["B2"] = "2026-12-01"
        cl["C2"] = "init"
        cl["D2"] = "Initial"
        wb.save(path)
        _inject_cached_values(path, {"Model - TEST": {"G2": "115.5"}})

    ws_ox = tmp_path / "ws_ox_style"
    ws_gc = tmp_path / "ws_gc_style"
    base_ox = ws_ox / "model" / "TEST-model-v01.xlsx"
    base_gc = ws_gc / "model" / "TEST-model-v01.xlsx"
    _build_styled_base(base_ox)
    _build_styled_base(base_gc)

    plan = {
        "ops": [
            {"op": "insert_columns", "sheet": "Model - TEST", "at": "H", "count": 1, "copy_style_from": "G"},
            {"op": "insert_rows", "sheet": "Model - TEST", "at": 4, "count": 1, "copy_style_from": 2},
        ],
        "added_period_cols": {"Model - TEST": ["H"]},
        "added_rows": {"Model - TEST": [4]},
        "cell_edits": [
            {"sheet": "Model - TEST", "cell": "H1", "value": "1Q27E"},
            {"sheet": "Model - TEST", "cell": "H2", "value": "=G2*1.05"},
            {"sheet": "Model - TEST", "cell": "H3", "value": 0.28},
            {"sheet": "Model - TEST", "cell": "F2", "value": 115.0, "note": "< 3Q26 6-K"},
        ],
        "changelog_entry": {
            "version": "v02",
            "date": "2026-12-06",
            "summary": "Style parity test",
        },
    }

    # Path A: openpyxl (P0)
    res_ox = model_edit.apply_edit_plan(
        baseline_path=base_ox,
        ticker="TEST",
        plan={**plan, "edit_engine": "openpyxl"},
        workspace_dir=ws_ox,
        skip_recalc=True,
    )

    # Path B: gridcraft receives the post-insert donor_path (already expanded & styled by insert.py)
    # and performs ONLY range.setValues cell writes (no structural commands).
    gc_cmds_seen: list[dict[str, Any]] = []
    gc_inputs_seen: list[Path] = []

    def _fake_gc(
        gridcraft_bin: str,
        input_path: Path,
        output_path: Path,
        commands: list[dict[str, Any]],
        *,
        timeout: int = 120,
    ) -> dict[str, Any]:
        gc_inputs_seen.append(input_path)
        gc_cmds_seen.extend(commands)
        wb = openpyxl.load_workbook(input_path, data_only=False)
        try:
            for cmd in commands:
                assert cmd["command"] == "range.setValues"
                assert cmd["params"]["parse"] is False
                sh_part, coord_part = cmd["params"]["range"].rsplit("!", 1)
                wb[sh_part.strip("'")][coord_part].value = cmd["params"]["values"][0][0]
            wb.save(output_path)
        finally:
            wb.close()
        return {"returncode": 0, "stdout": "", "stderr": "", "warnings": []}

    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    monkeypatch.setattr(
        model_edit, "run_gridcraft_script", create_autospec(model_edit.run_gridcraft_script, side_effect=_fake_gc)
    )
    res_gc = model_edit.apply_edit_plan(
        baseline_path=base_gc,
        ticker="TEST",
        plan=plan,
        workspace_dir=ws_gc,
        skip_recalc=True,
    )
    assert res_gc["coord_map"]["engine"] == "gridcraft"
    assert res_ox["coord_map"]["engine"] == "openpyxl"
    assert len(gc_inputs_seen) == 1
    assert gc_inputs_seen[0] != base_gc
    assert gc_cmds_seen and all(c["command"] == "range.setValues" for c in gc_cmds_seen)
    assert not hasattr(model_edit, "_apply_insert_ops_copy_style")

    def _cell_style_sig(cell: Any) -> tuple[Any, ...]:
        return (
            cell.font.name,
            cell.font.size,
            cell.font.bold,
            cell.font.italic,
            getattr(cell.font.color, "rgb", None),
            cell.fill.fill_type,
            getattr(cell.fill.fgColor, "rgb", None),
            cell.border.left.style if cell.border and cell.border.left else None,
            cell.border.right.style if cell.border and cell.border.right else None,
            cell.border.top.style if cell.border and cell.border.top else None,
            cell.border.bottom.style if cell.border and cell.border.bottom else None,
            cell.alignment.horizontal if cell.alignment else None,
            cell.number_format,
        )

    wb_ox = openpyxl.load_workbook(res_ox["candidate_path"], data_only=False)
    wb_gc = openpyxl.load_workbook(res_gc["candidate_path"], data_only=False)
    try:
        ws_o = wb_ox["Model - TEST"]
        ws_g = wb_gc["Model - TEST"]

        # Inserted column H copied style & width from G on both paths
        for coord in ("H1", "H2", "H3"):
            assert _cell_style_sig(ws_g[coord]) == _cell_style_sig(ws_o[coord]), f"style mismatch on {coord}"
        assert ws_g.column_dimensions["H"].width == pytest.approx(16.5)
        assert ws_g.column_dimensions["H"].width == pytest.approx(ws_o.column_dimensions["H"].width)

        # Inserted row 4 copied style & height from row 2 on both paths
        assert _cell_style_sig(ws_g["G4"]) == _cell_style_sig(ws_o["G4"])
        assert _cell_style_sig(ws_g["H4"]) == _cell_style_sig(ws_o["H4"])
        assert ws_g.row_dimensions[4].height == pytest.approx(22.0)
        assert ws_g.row_dimensions[4].height == pytest.approx(ws_o.row_dimensions[4].height)

        # Source note cell I2 (shifted from H after inserting col H) has identical source_note style
        assert ws_g["I2"].value == "< 3Q26 6-K"
        assert ws_o["I2"].value == "< 3Q26 6-K"
        assert _cell_style_sig(ws_g["I2"]) == _cell_style_sig(ws_o["I2"])
        assert getattr(ws_g["I2"].font.color, "rgb", "").endswith("FF0000")
    finally:
        wb_ox.close()
        wb_gc.close()


def test_restore_untouched_formulas_handles_shared_formula_slaves(tmp_path: Path) -> None:
    donor = tmp_path / "donor.xlsx"
    target = tmp_path / "target.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - TEST"
    ws["A1"] = 10
    ws["A2"] = 20
    ws["B1"] = '=_xll.BQL(A1, "IS_COMP_SALES/1M")'
    wb.save(donor)

    # Convert B1:B2 into a shared formula in donor XML
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(donor, "r") as zin:
        infos = zin.infolist()
        payload = {i.filename: zin.read(i.filename) for i in infos}
    root = etree.fromstring(payload["xl/worksheets/sheet1.xml"], parser)
    sd = root.find(f"{{{sml}}}sheetData")
    for c_el in sd.iter(f"{{{sml}}}c"):
        if c_el.get("r") == "B1":
            f_el = c_el.find(f"{{{sml}}}f")
            f_el.set("t", "shared")
            f_el.set("ref", "B1:B2")
            f_el.set("si", "0")
    for r_el in sd.findall(f"{{{sml}}}row"):
        if r_el.get("r") == "2":
            c2 = etree.SubElement(r_el, f"{{{sml}}}c", r="B2")
            etree.SubElement(c2, f"{{{sml}}}f", t="shared", si="0")
    payload["xl/worksheets/sheet1.xml"] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(donor, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)

    # Target mimics gridcraft expanding shared formula + uppercasing + removing spaces
    wb_t = openpyxl.Workbook()
    ws_t = wb_t.active
    ws_t.title = "Model - TEST"
    ws_t["A1"] = 10
    ws_t["A2"] = 20
    ws_t["B1"] = '=_XLL.BQL(A1,"IS_COMP_SALES/1M")'
    ws_t["B2"] = '=_XLL.BQL(A2,"IS_COMP_SALES/1M")'
    wb_t.save(target)

    res = model_edit.model_xlsx_hooks.restore_untouched_formulas_from_donor(
        target,
        donor,
        touched_cells={},
        touched_formula_cells={},
    )
    assert res["restored_count"] == 2
    assert res["diffs"] == []

    wb_check = openpyxl.load_workbook(target, data_only=False)
    try:
        assert wb_check["Model - TEST"]["B1"].value == '=_xll.BQL(A1, "IS_COMP_SALES/1M")'
        assert wb_check["Model - TEST"]["B2"].value == '=_xll.BQL(A2, "IS_COMP_SALES/1M")'
    finally:
        wb_check.close()


# ---------------------------------------------------------------------------
# 6. Lane 239 R5: --max-report, native JSON value types, error object handling
# ---------------------------------------------------------------------------


def test_model_check_preserves_json_types_and_classifies_error_objects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_json_types"
    cand = ws / "model" / "TEST-model-v01.xlsx"
    sha = _create_small_model(cand)

    # Expand with extra formula cells so each mismatch cell is distinct and in-scope
    wb = openpyxl.load_workbook(cand, data_only=False)
    try:
        sh = wb["Model - TEST"]
        sh["F4"] = "=E2"
        sh["G4"] = "=E2"
        sh["F5"] = "=E2"
        sh["G5"] = "=E2"
        sh["F6"] = "=E2"
        sh["G6"] = "=E2"
        sh["F7"] = "=E2"
        sh["G7"] = "=E2"
        wb.save(cand)
    finally:
        wb.close()
    _inject_cached_values(
        cand,
        {
            "Model - TEST": {
                "F2": "110.0",
                "G2": "115.5",
                "F3": "27.5",
                "G3": "28.875",
                "F4": "100.0",
                "G4": "100.0",
                "F5": "100.0",
                "G5": "100.0",
                "F6": "100.0",
                "G6": "100.0",
                "F7": "100.0",
                "G7": "100.0",
            }
        },
    )
    sha = model_fingerprint.file_sha256(cand)

    touched = ["F2", "G2", "F3", "G3", "F4", "G4", "F5", "G5", "F6", "G6", "F7", "G7"]
    coord_map = {
        "engine": "gridcraft",
        "baseline_path": str(cand),
        "baseline_sha256": sha,
        "candidate_sha256": sha,
        "ops": [],
        "touched_cells": {"Model - TEST": touched},
        "touched_formula_cells": {"Model - TEST": touched},
        "recalc_result": {"status": "success", "engine": "libreoffice"},
    }

    mismatches = [
        # 1. Native number vs numeric-looking string -> MUST NOT coerce; stays actionable
        {"cell": "'Model - TEST'!F2", "expected": 110.0, "actual": "110.0"},
        {"cell": "'Model - TEST'!G2", "expected": "115.5", "actual": 115.5},
        # 2. Error objects {"error": "#NAME?"} and {"error": "#VALUE!"} with numeric expected -> baseline_legacy
        {"cell": "'Model - TEST'!F3", "expected": 27.5, "actual": {"error": "#NAME?"}},
        {"cell": "'Model - TEST'!G3", "expected": 28.875, "actual": {"error": "#VALUE!"}},
        # 3. Bare strings "#NAME?" and "#VALUE!" are literal text in v0.20.0 (not error objects) -> actionable
        {"cell": "'Model - TEST'!F4", "expected": 100.0, "actual": "#NAME?"},
        {"cell": "'Model - TEST'!G4", "expected": 100.0, "actual": "#VALUE!"},
        # 4. Non-func-gap error object {"error": "#DIV/0!"} and string "#DIV/0!" -> actionable
        {"cell": "'Model - TEST'!F5", "expected": 100.0, "actual": {"error": "#DIV/0!"}},
        {"cell": "'Model - TEST'!G5", "expected": 100.0, "actual": "#DIV/0!"},
        # 5. String expected "100.0" + {"error": "#NAME?"} -> string not coerced to number -> actionable
        {"cell": "'Model - TEST'!F6", "expected": "100.0", "actual": {"error": "#NAME?"}},
        # 6. Native bool vs int -> MUST NOT treat True == 1 as numeric close -> actionable
        {"cell": "'Model - TEST'!G6", "expected": True, "actual": 1},
        # 7. Native numbers within tolerance -> skipped (no C13 finding)
        {"cell": "'Model - TEST'!F7", "expected": 100.0, "actual": 100.00001},
    ]

    fake_proc = subprocess.CompletedProcess(
        args=["/usr/local/bin/gridcraft-cli", "check", str(cand), "--json", "--max-report", "100000"],
        returncode=1,
        stdout=json.dumps(
            {
                "schema": "gridcraft-check/1",
                "tolerance": 1e-9,
                "files": [
                    {
                        "path": str(cand),
                        "opened": True,
                        "calc": {
                            "formulaCells": len(touched),
                            "checked": len(touched),
                            "matched": 1,
                            "mismatched": len(mismatches),
                            "noOracle": 0,
                            "volatile": 0,
                            "functions": [],
                            "mismatches": mismatches,
                        },
                    }
                ],
                "totals": {
                    "files": 1,
                    "opened": 1,
                    "formulaCells": len(touched),
                    "checked": len(touched),
                    "matched": 1,
                    "mismatched": len(mismatches),
                },
            }
        ),
        stderr="",
    )
    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    run_mock = create_autospec(subprocess.run, return_value=fake_proc)
    monkeypatch.setattr(model_check.subprocess, "run", run_mock)

    res = model_check.run_checks(
        candidate_path=cand,
        ticker="TEST",
        baseline_path=cand,
        coord_map=coord_map,
    )
    run_mock.assert_called_once()
    assert run_mock.call_args.args[0] == [
        "/usr/local/bin/gridcraft-cli",
        "check",
        str(cand),
        "--json",
        "--max-report",
        "100000",
    ]

    assert model_check._gc_error_code({"error": "#NAME?"}) == "#NAME?"
    assert model_check._gc_error_code({"error": "#VALUE!"}) == "#VALUE!"
    assert model_check._gc_error_code("#NAME?") is None
    assert model_check._gc_error_code("#VALUE!") is None

    c13_by_cell = {
        f["cell"]: f["severity_class"]
        for f in res["findings"]
        if f["check_id"] == "C13" and f.get("sheet") == "Model - TEST"
    }
    assert c13_by_cell["F2"] == "actionable"
    assert c13_by_cell["G2"] == "actionable"
    assert c13_by_cell["F3"] == "baseline_legacy"
    assert c13_by_cell["G3"] == "baseline_legacy"
    assert c13_by_cell["F4"] == "actionable"
    assert c13_by_cell["G4"] == "actionable"
    assert c13_by_cell["F5"] == "actionable"
    assert c13_by_cell["G5"] == "actionable"
    assert c13_by_cell["F6"] == "actionable"
    assert c13_by_cell["G6"] == "actionable"
    assert "F7" not in c13_by_cell


# ---------------------------------------------------------------------------
# 7. Lane 239 R6: pure structural skip, always merge donor, truncated mismatches
# ---------------------------------------------------------------------------


def _inject_sheet_extlst(xlsx_path: Path, sheet_name: str, marker_uri: str) -> bytes:
    """Inject a custom ``<extLst>`` (mimicking slicer/x14 extensions) into ``sheet_name`` and return its raw XML."""
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {i.filename: zin.read(i.filename) for i in infos}
    wb_root = etree.fromstring(payload["xl/workbook.xml"], parser)
    rels_root = etree.fromstring(payload["xl/_rels/workbook.xml.rels"], parser)
    rid_to_target = {r.get("Id"): r.get("Target") for r in rels_root}
    target_part = ""
    for sh in wb_root.iter(f"{{{sml}}}sheet"):
        if sh.get("name") == sheet_name:
            rid = sh.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
            tgt = (rid_to_target.get(rid, "") or "").lstrip("/")
            target_part = tgt if tgt.startswith("xl/") else f"xl/{tgt}"
            break
    assert target_part, f"sheet {sheet_name!r} not found"
    root = etree.fromstring(payload[target_part], parser)
    ext_lst = etree.SubElement(root, f"{{{sml}}}extLst")
    etree.SubElement(ext_lst, f"{{{sml}}}ext", uri=marker_uri)
    new_bytes = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    payload[target_part] = new_bytes
    with zipfile.ZipFile(xlsx_path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)
    return new_bytes


def _read_sheet_xml_bytes(xlsx_path: Path, sheet_name: str) -> bytes:
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        payload = {i.filename: zin.read(i.filename) for i in zin.infolist()}
    wb_root = etree.fromstring(payload["xl/workbook.xml"], parser)
    rels_root = etree.fromstring(payload["xl/_rels/workbook.xml.rels"], parser)
    rid_to_target = {r.get("Id"): r.get("Target") for r in rels_root}
    for sh in wb_root.iter(f"{{{sml}}}sheet"):
        if sh.get("name") == sheet_name:
            rid = sh.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
            tgt = (rid_to_target.get(rid, "") or "").lstrip("/")
            part = tgt if tgt.startswith("xl/") else f"xl/{tgt}"
            return payload[part]
    raise AssertionError(f"sheet {sheet_name!r} not found in {xlsx_path}")


def test_model_edit_skips_gridcraft_on_pure_structural_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_pure_struct"
    base = ws / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base)
    wb = openpyxl.load_workbook(base, data_only=False)
    try:
        dash = wb.create_sheet("Dashboard")
        dash["A1"] = "KPI Dashboard"
        dash["B2"] = "=1+1"
        wb.save(base)
    finally:
        wb.close()
    _inject_cached_values(base, {"Model - TEST": {"F2": "110.0", "G2": "115.5", "F3": "27.5", "G3": "28.875"}, "Dashboard": {"B2": "2"}})
    orig_dash_xml = _inject_sheet_extlst(base, "Dashboard", "{SLICER-EXT-PURE-STRUCT}")

    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    gc_mock = create_autospec(model_edit.run_gridcraft_script)
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_mock)

    plan = {
        "ops": [{"op": "insert_columns", "sheet": "Model - TEST", "at": "H", "count": 1}],
        "added_period_cols": {"Model - TEST": ["H"]},
    }
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="TEST",
        plan=plan,
        workspace_dir=ws,
        skip_recalc=True,
    )

    gc_mock.assert_not_called()
    assert res["coord_map"]["engine"] == "openpyxl"
    cand = Path(res["candidate_path"])
    assert _read_sheet_xml_bytes(cand, "Dashboard") == orig_dash_xml
    wb_out = openpyxl.load_workbook(cand, data_only=False)
    try:
        assert wb_out["Model - TEST"]["I1"].value == "Notes"
    finally:
        wb_out.close()


def test_model_edit_merges_untouched_sheets_from_donor_after_gridcraft_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_gc_donor_merge"
    base = ws / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base)
    wb = openpyxl.load_workbook(base, data_only=False)
    try:
        slicer_sh = wb.create_sheet("SlicerDashboard")
        slicer_sh["A1"] = "Slicer Region"
        slicer_sh["B2"] = "=2+3"
        wb.save(base)
    finally:
        wb.close()
    _inject_cached_values(
        base,
        {"Model - TEST": {"F2": "110.0", "G2": "115.5", "F3": "27.5", "G3": "28.875"}, "SlicerDashboard": {"B2": "5"}},
    )
    orig_slicer_xml = _inject_sheet_extlst(base, "SlicerDashboard", "{SLICER-EXT-KEEP-FROM-DONOR}")

    def _fake_gc_drops_untouched_features(
        gridcraft_bin: str,
        input_path: Path,
        output_path: Path,
        commands: list[dict[str, Any]],
        *,
        timeout: int = 120,
    ) -> dict[str, Any]:
        wb_g = openpyxl.load_workbook(input_path, data_only=False)
        try:
            for cmd in commands:
                assert cmd["command"] == "range.setValues"
                sh_part, coord_part = cmd["params"]["range"].rsplit("!", 1)
                wb_g[sh_part.strip("'")][coord_part].value = cmd["params"]["values"][0][0]
            # Simulate gridcraft full-workbook resave mutating/dropping features on untouched SlicerDashboard
            wb_g["SlicerDashboard"]["A1"].value = "CORRUPTED_BY_RESAVE"
            wb_g.save(output_path)
        finally:
            wb_g.close()
        return {"returncode": 0, "stdout": "", "stderr": "", "warnings": []}

    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    gc_mock = create_autospec(model_edit.run_gridcraft_script, side_effect=_fake_gc_drops_untouched_features)
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_mock)

    # Plain value write only (no style_role, no note, no changelog_entry -> needs_openpyxl_save is False,
    # and no other-company sheets -> non_target_sheets is empty)
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="TEST",
        plan={"cell_edits": [{"sheet": "Model - TEST", "cell": "F2", "value": 123.0}]},
        workspace_dir=ws,
        skip_recalc=True,
    )

    gc_mock.assert_called_once()
    assert res["coord_map"]["engine"] == "gridcraft"
    cand = Path(res["candidate_path"])
    # Untouched sheet MUST come byte-for-byte from donor (keeping extLst & original cell content)
    assert _read_sheet_xml_bytes(cand, "SlicerDashboard") == orig_slicer_xml
    wb_out = openpyxl.load_workbook(cand, data_only=False)
    try:
        assert wb_out["Model - TEST"]["F2"].value == 123.0
        assert wb_out["SlicerDashboard"]["A1"].value == "Slicer Region"
    finally:
        wb_out.close()


@pytest.mark.parametrize(
    "case_name,calc_mismatched,totals_mismatched",
    [
        ("calc_mismatched_gt_returned", 120000, 120000),
        ("totals_mismatched_gt_returned", None, 50),
    ],
)
def test_model_check_marks_independent_verify_false_when_mismatches_truncated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    calc_mismatched: int | None,
    totals_mismatched: int,
) -> None:
    ws = tmp_path / f"ws_trunc_{case_name}"
    rdir = ws / "research" / "2026-12-06-model-TEST"
    cand = ws / "model" / "TEST-model-v01.xlsx"
    sha = _create_small_model(cand)
    _write_matching_consensus(rdir, cand, sha)

    cm_path = rdir / "model_dump" / "coord_map.json"
    cm_path.write_text(
        json.dumps(
            {
                "engine": "gridcraft",
                "baseline_path": str(cand),
                "baseline_sha256": sha,
                "candidate_sha256": sha,
                "ops": [],
                "touched_cells": {"Model - TEST": ["G2"]},
                "touched_formula_cells": {"Model - TEST": ["G2"]},
                "recalc_result": {"status": "success", "engine": "libreoffice"},
            }
        ),
        encoding="utf-8",
    )

    calc_block: dict[str, Any] = {
        "formulaCells": 4,
        "checked": 4,
        "matched": 0,
        "noOracle": 0,
        "volatile": 0,
        "functions": [],
        "mismatches": [
            {
                "cell": "'Model - TEST'!G2",
                "expected": 115.5,
                "actual": 999.0,
            }
        ],
    }
    if calc_mismatched is not None:
        calc_block["mismatched"] = calc_mismatched

    fake_proc = subprocess.CompletedProcess(
        args=["/usr/local/bin/gridcraft-cli", "check", str(cand), "--json", "--max-report", "100000"],
        returncode=1,
        stdout=json.dumps(
            {
                "schema": "gridcraft-check/1",
                "tolerance": 1e-9,
                "files": [{"path": str(cand), "opened": True, "calc": calc_block}],
                "totals": {
                    "files": 1,
                    "opened": 1,
                    "formulaCells": 4,
                    "checked": 4,
                    "matched": 0,
                    "mismatched": totals_mismatched,
                },
            }
        ),
        stderr="",
    )
    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    monkeypatch.setattr(model_check.subprocess, "run", create_autospec(subprocess.run, return_value=fake_proc))

    res = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="TEST",
        research_dir=rdir,
        candidate_path=cand,
        baseline_path=cand,
        coord_map_path=cm_path,
        run_id=f"run-trunc-{case_name}",
    )

    assert res["independent_verify"] is False
    assert res["calc_engine"] == "libreoffice"
    assert res["ledger"]["independent_verify"] is False
    assert res["ledger"]["calc_engine"] == "libreoffice"
    assert any("第二引擎差异过多，明细被截断" in n for n in res["optional_notices"])

    check_md = Path(res["check_md_path"]).read_text(encoding="utf-8")
    assert "independent_verify: false" in check_md
    assert "第二引擎差异过多，明细被截断" in check_md

    c13_g2 = [
        f
        for f in res["findings"]
        if f["check_id"] == "C13" and f.get("sheet") == "Model - TEST" and f.get("cell") == "G2"
    ]
    assert len(c13_g2) == 1
    assert c13_g2[0]["severity_class"] == "actionable"


# ---------------------------------------------------------------------------
# 8. Lane 239 R7: narrow gridcraft merge scope & drop stale calcChain.xml
# ---------------------------------------------------------------------------


def _inject_calc_chain(xlsx_path: Path) -> None:
    """Inject ``xl/calcChain.xml``, its workbook rel, and its ``[Content_Types].xml`` override."""
    pkg_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    ct_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {i.filename: zin.read(i.filename) for i in infos}

    cc_root = etree.Element(f"{{{sml}}}calcChain", nsmap={None: sml})
    etree.SubElement(cc_root, f"{{{sml}}}c", r="F2", i="1")
    cc_bytes = etree.tostring(cc_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    if "xl/calcChain.xml" not in payload:
        zi = zipfile.ZipInfo("xl/calcChain.xml")
        zi.compress_type = zipfile.ZIP_DEFLATED
        infos.append(zi)
    payload["xl/calcChain.xml"] = cc_bytes

    rels_root = etree.fromstring(payload["xl/_rels/workbook.xml.rels"], parser)
    used_ids = {r.get("Id") or "" for r in rels_root.findall(f"{{{pkg_rel_ns}}}Relationship")}
    n = 1
    while f"rId{n}" in used_ids:
        n += 1
    etree.SubElement(
        rels_root,
        f"{{{pkg_rel_ns}}}Relationship",
        Id=f"rId{n}",
        Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/calcChain",
        Target="calcChain.xml",
    )
    payload["xl/_rels/workbook.xml.rels"] = etree.tostring(
        rels_root, xml_declaration=True, encoding="UTF-8", standalone=True
    )

    ct_root = etree.fromstring(payload["[Content_Types].xml"], parser)
    etree.SubElement(
        ct_root,
        f"{{{ct_ns}}}Override",
        PartName="/xl/calcChain.xml",
        ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.calcChain+xml",
    )
    payload["[Content_Types].xml"] = etree.tostring(
        ct_root, xml_declaration=True, encoding="UTF-8", standalone=True
    )

    with zipfile.ZipFile(xlsx_path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)


def test_model_edit_gridcraft_keeps_prior_recast_sheet_from_donor_and_omits_empty_touched_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_prior_recast_donor"
    base = ws / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base)
    wb = openpyxl.load_workbook(base, data_only=False)
    try:
        summary = wb.create_sheet("Summary")
        summary["A1"] = "Summary"
        summary["B2"] = 10.0
        wb.save(base)
    finally:
        wb.close()
    _inject_cached_values(base, {"Model - TEST": {"F2": "110.0", "G2": "115.5", "F3": "27.5", "G3": "28.875"}})
    orig_model_xml = _inject_sheet_extlst(base, "Model - TEST", "{PRIOR-RECAST-DONOR-KEEP}")

    def _fake_gc_corrupts_prior_recast_sheet(
        gridcraft_bin: str,
        input_path: Path,
        output_path: Path,
        commands: list[dict[str, Any]],
        *,
        timeout: int = 120,
    ) -> dict[str, Any]:
        wb_g = openpyxl.load_workbook(input_path, data_only=False)
        try:
            for cmd in commands:
                sh_part, coord_part = cmd["params"]["range"].rsplit("!", 1)
                wb_g[sh_part.strip("'")][coord_part].value = cmd["params"]["values"][0][0]
            # Simulate gridcraft full-workbook resave mutating Model - TEST (which only had prior recast_actual_cells)
            wb_g["Model - TEST"]["A1"].value = "CORRUPTED_BY_GRIDCRAFT"
            wb_g.save(output_path)
        finally:
            wb_g.close()
        return {"returncode": 0, "stdout": "", "stderr": "", "warnings": []}

    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    gc_mock = create_autospec(model_edit.run_gridcraft_script, side_effect=_fake_gc_corrupts_prior_recast_sheet)
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_mock)

    prior_cm = {
        "schema_version": 1,
        "engine": "gridcraft",
        "ticker": "TEST",
        "baseline_path": str(base),
        "baseline_sha256": model_fingerprint.file_sha256(base),
        "ops": [],
        "touched_cells": {},
        "touched_formula_cells": {},
        "recast_actual_cells": {"Model - TEST": ["F2"]},
    }
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="TEST",
        plan={"cell_edits": [{"sheet": "Summary", "cell": "B2", "value": 42.0}]},
        workspace_dir=ws,
        prior_coord_map=prior_cm,
        skip_recalc=True,
    )

    gc_mock.assert_called_once()
    assert res["coord_map"]["engine"] == "gridcraft"
    assert res["coord_map"]["touched_cells"] == {"Summary": ["B2"]}
    assert "Model - TEST" not in res["coord_map"]["touched_cells"]
    cand = Path(res["candidate_path"])
    assert _read_sheet_xml_bytes(cand, "Model - TEST") == orig_model_xml
    wb_out = openpyxl.load_workbook(cand, data_only=False)
    try:
        assert wb_out["Summary"]["B2"].value == 42.0
        assert wb_out["Model - TEST"]["A1"].value == "RMB MM (FY ends Dec)"
    finally:
        wb_out.close()


def test_model_edit_gridcraft_keeps_insert_only_and_empty_added_cols_sheets_from_donor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_insert_only_donor"
    base = ws / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base)
    wb = openpyxl.load_workbook(base, data_only=False)
    try:
        aux = wb.create_sheet("TEST Segments")
        aux["A1"] = "AUX Header"
        aux["F1"] = "3Q26"
        aux["G1"] = "AuxNotes"
        aux["F2"] = 50.0
        empty_sh = wb.create_sheet("EmptyColsSheet")
        empty_sh["A1"] = "KeepOriginal"
        summary = wb.create_sheet("Summary")
        summary["A1"] = "Summary"
        summary["B2"] = 10.0
        wb.save(base)
    finally:
        wb.close()
    _inject_cached_values(base, {"Model - TEST": {"F2": "110.0", "G2": "115.5", "F3": "27.5", "G3": "28.875"}})
    _inject_sheet_extlst(base, "TEST Segments", "{AUX-INSERT-ONLY-DONOR}")
    _inject_sheet_extlst(base, "EmptyColsSheet", "{EMPTY-ADDED-COLS-DONOR}")

    donor_xml_after_insert: dict[str, bytes] = {}

    def _fake_gc_corrupts_insert_only_sheets(
        gridcraft_bin: str,
        input_path: Path,
        output_path: Path,
        commands: list[dict[str, Any]],
        *,
        timeout: int = 120,
    ) -> dict[str, Any]:
        # Capture exact post-insert donor XML bytes for sheets that have NO cell writes
        donor_xml_after_insert["TEST Segments"] = _read_sheet_xml_bytes(input_path, "TEST Segments")
        donor_xml_after_insert["EmptyColsSheet"] = _read_sheet_xml_bytes(input_path, "EmptyColsSheet")
        wb_g = openpyxl.load_workbook(input_path, data_only=False)
        try:
            for cmd in commands:
                sh_part, coord_part = cmd["params"]["range"].rsplit("!", 1)
                wb_g[sh_part.strip("'")][coord_part].value = cmd["params"]["values"][0][0]
            wb_g["TEST Segments"]["A1"].value = "CORRUPTED_AUX"
            wb_g["EmptyColsSheet"]["A1"].value = "CORRUPTED_EMPTY"
            wb_g.save(output_path)
        finally:
            wb_g.close()
        return {"returncode": 0, "stdout": "", "stderr": "", "warnings": []}

    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    gc_mock = create_autospec(model_edit.run_gridcraft_script, side_effect=_fake_gc_corrupts_insert_only_sheets)
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_mock)

    plan = {
        "ops": [{"op": "insert_columns", "sheet": "TEST Segments", "at": "G", "count": 1}],
        "added_period_cols": {"TEST Segments": ["G"], "EmptyColsSheet": []},
        "cell_edits": [{"sheet": "Summary", "cell": "B2", "value": 99.0}],
    }
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="TEST",
        plan=plan,
        workspace_dir=ws,
        skip_recalc=True,
    )

    gc_mock.assert_called_once()
    assert res["coord_map"]["engine"] == "gridcraft"
    assert res["coord_map"]["touched_cells"] == {"Summary": ["B2"]}
    cand = Path(res["candidate_path"])
    assert _read_sheet_xml_bytes(cand, "TEST Segments") == donor_xml_after_insert["TEST Segments"]
    assert _read_sheet_xml_bytes(cand, "EmptyColsSheet") == donor_xml_after_insert["EmptyColsSheet"]
    assert b"{AUX-INSERT-ONLY-DONOR}" in _read_sheet_xml_bytes(cand, "TEST Segments")
    assert b"{EMPTY-ADDED-COLS-DONOR}" in _read_sheet_xml_bytes(cand, "EmptyColsSheet")
    wb_out = openpyxl.load_workbook(cand, data_only=False)
    try:
        assert wb_out["Summary"]["B2"].value == 99.0
        assert wb_out["TEST Segments"]["A1"].value == "AUX Header"
        assert wb_out["TEST Segments"]["H1"].value == "AuxNotes"
        assert wb_out["EmptyColsSheet"]["A1"].value == "KeepOriginal"
    finally:
        wb_out.close()


def test_model_edit_gridcraft_drops_stale_calc_chain_while_p0_preserves_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_gc = tmp_path / "ws_cc_gc"
    ws_p0 = tmp_path / "ws_cc_p0"
    base_gc = ws_gc / "model" / "TEST-model-v01.xlsx"
    base_p0 = ws_p0 / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base_gc)
    _create_small_model(base_p0)
    _inject_calc_chain(base_gc)
    _inject_calc_chain(base_p0)

    def _fake_gc_write(
        gridcraft_bin: str,
        input_path: Path,
        output_path: Path,
        commands: list[dict[str, Any]],
        *,
        timeout: int = 120,
    ) -> dict[str, Any]:
        wb_g = openpyxl.load_workbook(input_path, data_only=False)
        try:
            for cmd in commands:
                sh_part, coord_part = cmd["params"]["range"].rsplit("!", 1)
                wb_g[sh_part.strip("'")][coord_part].value = cmd["params"]["values"][0][0]
            wb_g.save(output_path)
        finally:
            wb_g.close()
        return {"returncode": 0, "stdout": "", "stderr": "", "warnings": []}

    pkg_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    ct_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
    parser = etree.XMLParser(resolve_entities=False, no_network=True)

    # Path A: gridcraft path -> removes xl/calcChain.xml, its rel, and its [Content_Types].xml override
    which_mock = create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    gc_mock = create_autospec(model_edit.run_gridcraft_script, side_effect=_fake_gc_write)
    monkeypatch.setattr(model_edit.shutil, "which", which_mock)
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_mock)

    res_gc = model_edit.apply_edit_plan(
        baseline_path=base_gc,
        ticker="TEST",
        plan={"cell_edits": [{"sheet": "Model - TEST", "cell": "F2", "value": 123.0}]},
        workspace_dir=ws_gc,
        skip_recalc=True,
    )
    gc_mock.assert_called_once()
    assert res_gc["coord_map"]["engine"] == "gridcraft"
    cand_gc = Path(res_gc["candidate_path"])
    with zipfile.ZipFile(cand_gc, "r") as zgc:
        names_gc = set(zgc.namelist())
        assert "xl/calcChain.xml" not in names_gc
        rels_gc = etree.fromstring(zgc.read("xl/_rels/workbook.xml.rels"), parser)
        assert not any(
            (r.get("Type") or "").endswith("/calcChain") or (r.get("Target") or "").endswith("calcChain.xml")
            for r in rels_gc.findall(f"{{{pkg_rel_ns}}}Relationship")
        )
        ct_gc = etree.fromstring(zgc.read("[Content_Types].xml"), parser)
        assert not any(
            (o.get("PartName") or "").lower().endswith("calcchain.xml")
            or (o.get("ContentType") or "") == "application/vnd.openxmlformats-officedocument.spreadsheetml.calcChain+xml"
            for o in ct_gc.findall(f"{{{ct_ns}}}Override")
        )
    wb_gc = openpyxl.load_workbook(cand_gc, data_only=False)
    try:
        assert wb_gc["Model - TEST"]["F2"].value == 123.0
    finally:
        wb_gc.close()

    # Path B: P0 openpyxl path -> keeps calcChain behavior unchanged
    which_mock.return_value = None
    res_p0 = model_edit.apply_edit_plan(
        baseline_path=base_p0,
        ticker="TEST",
        plan={"cell_edits": [{"sheet": "Model - TEST", "cell": "F2", "value": 123.0}]},
        workspace_dir=ws_p0,
        skip_recalc=True,
    )
    assert res_p0["coord_map"]["engine"] == "openpyxl"
    cand_p0 = Path(res_p0["candidate_path"])
    with zipfile.ZipFile(cand_p0, "r") as zp0:
        names_p0 = set(zp0.namelist())
        assert "xl/calcChain.xml" in names_p0
        rels_p0 = etree.fromstring(zp0.read("xl/_rels/workbook.xml.rels"), parser)
        assert any(
            (r.get("Type") or "").endswith("/calcChain")
            for r in rels_p0.findall(f"{{{pkg_rel_ns}}}Relationship")
        )
        ct_p0 = etree.fromstring(zp0.read("[Content_Types].xml"), parser)
        assert any(
            (o.get("PartName") or "") == "/xl/calcChain.xml"
            for o in ct_p0.findall(f"{{{ct_ns}}}Override")
        )


# ---------------------------------------------------------------------------
# 9. Lane 239 R8: clone_columns falls back to P0 & post-merge prior recast re-validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("same_sheet_edit", [False, True])
def test_model_edit_clone_columns_uses_p0_instead_of_gridcraft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same_sheet_edit: bool,
) -> None:
    ws = tmp_path / f"ws_clone_p0_{'same' if same_sheet_edit else 'cross'}"
    base = ws / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base)
    wb = openpyxl.load_workbook(base, data_only=False)
    try:
        ws_m = wb["Model - TEST"]
        ws_m["G2"].number_format = "#,##0.0"
        ws_m["G2"].fill = openpyxl.styles.PatternFill(fill_type="solid", fgColor="FFFFC8")
        ws_m.column_dimensions["G"].width = 16.5
        summary = wb.create_sheet("Summary")
        summary["A1"] = "Summary"
        summary["B2"] = 10.0
        dash = wb.create_sheet("Dashboard")
        dash["A1"] = "KeepUntouched"
        wb.save(base)
    finally:
        wb.close()
    _inject_cached_values(base, {"Model - TEST": {"F2": "110.0", "G2": "115.5", "F3": "27.5", "G3": "28.875"}})
    orig_dash_xml = _inject_sheet_extlst(base, "Dashboard", "{CLONE-COLS-P0-DONOR}")

    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    gc_mock = create_autospec(model_edit.run_gridcraft_script)
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_mock)

    plan: dict[str, Any] = {
        "ops": [{"op": "insert_columns", "sheet": "Model - TEST", "at": "H", "count": 1}],
        "added_period_cols": {"Model - TEST": ["H"]},
        "clone_columns": [{"sheet": "Model - TEST", "src_col": "G", "dst_col": "H"}],
        "cell_edits": (
            [{"sheet": "Model - TEST", "cell": "H2", "value": "=G2*1.05"}]
            if same_sheet_edit
            else [{"sheet": "Summary", "cell": "B2", "value": 88.0}]
        ),
    }
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="TEST",
        plan=plan,
        workspace_dir=ws,
        skip_recalc=True,
    )

    gc_mock.assert_not_called()
    assert res["coord_map"]["engine"] == "openpyxl"
    cand = Path(res["candidate_path"])
    assert _read_sheet_xml_bytes(cand, "Dashboard") == orig_dash_xml
    wb_out = openpyxl.load_workbook(cand, data_only=False)
    try:
        assert wb_out["Model - TEST"]["H2"].number_format == "#,##0.0"
        assert (wb_out["Model - TEST"]["H2"].fill.fgColor.rgb or "").endswith("FFFFC8")
        if same_sheet_edit:
            assert wb_out["Model - TEST"]["H2"].value == "=G2*1.05"
        else:
            assert wb_out["Summary"]["B2"].value == 88.0
    finally:
        wb_out.close()


@pytest.mark.parametrize(
    "case_name,donor_hdr,donor_val,gc_hdr,gc_val,expect_kept",
    [
        ("donor_valid_gc_corrupted", "3Q26", 115.0, "3Q26E", None, True),
        ("donor_invalid_gc_faked_valid", "3Q26E", "=E2*1.1", "3Q26", 115.0, False),
    ],
)
def test_model_edit_gridcraft_revalidates_prior_recast_after_donor_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    donor_hdr: str,
    donor_val: Any,
    gc_hdr: str,
    gc_val: Any,
    expect_kept: bool,
) -> None:
    ws = tmp_path / f"ws_recast_post_merge_{case_name}"
    base = ws / "model" / "TEST-model-v01.xlsx"
    _create_small_model(base)
    wb = openpyxl.load_workbook(base, data_only=False)
    try:
        wb["Model - TEST"]["F1"] = donor_hdr
        wb["Model - TEST"]["F2"] = donor_val
        summary = wb.create_sheet("Summary")
        summary["A1"] = "Summary"
        summary["B2"] = 10.0
        wb.save(base)
    finally:
        wb.close()
    _inject_cached_values(base, {"Model - TEST": {"G2": "115.5", "F3": "27.5", "G3": "28.875"}})

    def _fake_gc_mutates_untouched_recast_sheet(
        gridcraft_bin: str,
        input_path: Path,
        output_path: Path,
        commands: list[dict[str, Any]],
        *,
        timeout: int = 120,
    ) -> dict[str, Any]:
        wb_g = openpyxl.load_workbook(input_path, data_only=False)
        try:
            for cmd in commands:
                sh_part, coord_part = cmd["params"]["range"].rsplit("!", 1)
                wb_g[sh_part.strip("'")][coord_part].value = cmd["params"]["values"][0][0]
            # Mutate untouched Model - TEST in the pre-merge gridcraft temp file so pre-merge
            # re-validation would disagree with the post-merge donor-restored candidate.
            wb_g["Model - TEST"]["F1"].value = gc_hdr
            wb_g["Model - TEST"]["F2"].value = gc_val
            wb_g.save(output_path)
        finally:
            wb_g.close()
        return {"returncode": 0, "stdout": "", "stderr": "", "warnings": []}

    monkeypatch.setattr(
        model_edit.shutil, "which", create_autospec(shutil.which, return_value="/usr/local/bin/gridcraft-cli")
    )
    gc_mock = create_autospec(
        model_edit.run_gridcraft_script, side_effect=_fake_gc_mutates_untouched_recast_sheet
    )
    monkeypatch.setattr(model_edit, "run_gridcraft_script", gc_mock)

    prior_cm = {
        "schema_version": 1,
        "engine": "gridcraft",
        "ticker": "TEST",
        "baseline_path": str(base),
        "baseline_sha256": model_fingerprint.file_sha256(base),
        "ops": [],
        "touched_cells": {},
        "touched_formula_cells": {},
        "recast_actual_cells": {"Model - TEST": ["F2"]},
    }
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="TEST",
        plan={"cell_edits": [{"sheet": "Summary", "cell": "B2", "value": 42.0}]},
        workspace_dir=ws,
        prior_coord_map=prior_cm,
        skip_recalc=True,
    )

    gc_mock.assert_called_once()
    assert res["coord_map"]["engine"] == "gridcraft"
    recast_for_sh = res["coord_map"].get("recast_actual_cells", {}).get("Model - TEST") or []
    assert ("F2" in recast_for_sh) is expect_kept
    wb_out = openpyxl.load_workbook(res["candidate_path"], data_only=False)
    try:
        assert wb_out["Summary"]["B2"].value == 42.0
        assert wb_out["Model - TEST"]["F1"].value == donor_hdr
        assert wb_out["Model - TEST"]["F2"].value == donor_val
    finally:
        wb_out.close()
