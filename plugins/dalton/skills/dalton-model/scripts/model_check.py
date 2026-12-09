#!/usr/bin/env python3
"""Round-scoped 4-class model checker, fallback ledger writer, and verify-done validator (modeling v2 §3.2, §6.1, §6.4, §8.4, §8.7).

Subcommands:
    check         Run C01-C14 checks on round-scoped edits and write model-check.md,
                  model-review-pack.md, remaining-issues.md, and model-verification.json.
    write-ledger  Fallback ledger writer invoked when check/recalc/diff/note stages time out
                  or exit empty before generating stage reports.
    verify-done   Authoritative terminal contract verifier reading model-verification.json.

Standalone script (stdlib + openpyxl + lxml only).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import zipfile

from lxml import etree
import openpyxl
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string, get_column_letter

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import model_consensus  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
import model_readable  # noqa: E402
import model_style  # noqa: E402
import model_xlsx_hooks  # noqa: E402

_EXCEL_ERRORS = (
    "#DIV/0!", "#REF!", "#NAME?", "#VALUE!", "#N/A",
    "#NUM!", "#NULL!", "#ERROR!", "#SPILL!", "#CALC!",
)
_ERROR_SHAPE = re.compile(r"^#(?:N/A|[A-Z0-9/]+[!?])$")
_YOY_LABEL_RE = re.compile(r"(?:\byoy\b|y/y|y-o-y|同比)", re.IGNORECASE)
_CHECK_ROW_LABEL_RE = re.compile(r"(?:\b(?:check|flag|status|test|alert|error|audit)\b|校验|核对|检查)", re.IGNORECASE)
_SINGLE_ENGINE_LINE = "本轮复算只用一个引擎"
_DUAL_ENGINE_LINE = "LibreOffice + gridcraft 双引擎交叉核验"


def _parse_json_object_from_text(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(s[start : end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _opt_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return int(val)
    return None


def _gc_json_number(val: Any) -> float | None:
    """Return finite float only for native JSON numbers (no bool or string coercion)."""
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        return f if math.isfinite(f) else None
    return None


def _gc_error_code(val: Any) -> str | None:
    """Extract normalized Excel error code only from a v0.20.0 ``{"error": "#..."}`` object (strings are text)."""
    if not (isinstance(val, dict) and isinstance(val.get("error"), str)):
        return None
    s = val["error"].strip().upper()
    return s if _ERROR_SHAPE.match(s) else None


def _summarize_gridcraft_check_payload(
    parsed: dict[str, Any],
    *,
    candidate_path: Path | None = None,
) -> dict[str, Any]:
    """Normalize ``gridcraft-cli check --json`` v0.20.0 (``gridcraft-check/1``) payload."""
    files_raw = parsed.get("files")
    file_entries = [f for f in files_raw if isinstance(f, dict)] if isinstance(files_raw, list) else []
    totals = parsed.get("totals") if isinstance(parsed.get("totals"), dict) else None

    target_file: dict[str, Any] | None = None
    if len(file_entries) == 1:
        target_file = file_entries[0]
    elif file_entries and candidate_path is not None:
        cand_res = str(candidate_path.resolve())
        cand_name = candidate_path.name
        for f_ent in file_entries:
            raw_p = str(f_ent.get("path") or "").strip()
            if not raw_p:
                continue
            try:
                if str(Path(raw_p).expanduser().resolve()) == cand_res:
                    target_file = f_ent
                    break
            except Exception:
                pass
        if target_file is None:
            for f_ent in file_entries:
                raw_p = str(f_ent.get("path") or "").strip()
                if raw_p and Path(raw_p).name == cand_name:
                    target_file = f_ent
                    break

    opened = False
    if target_file is not None:
        raw_opened = target_file.get("opened")
        if isinstance(raw_opened, bool):
            opened = raw_opened
        elif target_file.get("openError") or target_file.get("error"):
            opened = False
    if totals is not None:
        tot_opened = _opt_int(totals.get("opened"))
        if tot_opened is not None and tot_opened <= 0:
            opened = False

    calc = (
        target_file.get("calc")
        if (opened and isinstance(target_file, dict) and isinstance(target_file.get("calc"), dict))
        else None
    )

    mismatches: list[dict[str, Any]] = []
    if opened and calc is not None and isinstance(calc.get("mismatches"), list):
        mismatches = [m for m in calc["mismatches"] if isinstance(m, dict)]

    functions: dict[str, dict[str, Any]] = {}
    raw_funcs: Any = None
    if opened and calc is not None and "functions" in calc:
        raw_funcs = calc.get("functions")
    elif opened and totals is not None and "functions" in totals:
        raw_funcs = totals.get("functions")
    if isinstance(raw_funcs, list):
        for item in raw_funcs:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("name") or item.get("function") or "").strip()
            if not fname:
                continue
            functions[fname] = {
                "checked": _opt_int(item.get("checked")),
                "mismatched": _opt_int(item.get("mismatched")),
                "primary": _opt_int(item.get("primary")),
            }
    elif isinstance(raw_funcs, dict):
        for fname, fval in raw_funcs.items():
            if isinstance(fval, dict):
                functions[str(fname)] = {
                    "checked": _opt_int(fval.get("checked")),
                    "mismatched": _opt_int(fval.get("mismatched")),
                    "primary": _opt_int(fval.get("primary")),
                }

    formula_cells: int | None = None
    checked: int | None = None
    mismatched: int | None = None
    matched: int | None = None
    no_oracle: int | None = None
    volatile: int | None = None
    if opened:
        if calc is not None:
            formula_cells = _opt_int(calc.get("formulaCells"))
            checked = _opt_int(calc.get("checked"))
            mismatched = _opt_int(calc.get("mismatched"))
            matched = _opt_int(calc.get("matched"))
            no_oracle = _opt_int(calc.get("noOracle"))
            volatile = _opt_int(calc.get("volatile"))
        if totals is not None:
            if formula_cells is None:
                formula_cells = _opt_int(totals.get("formulaCells"))
            if checked is None:
                checked = _opt_int(totals.get("checked"))
            if mismatched is None:
                mismatched = _opt_int(totals.get("mismatched"))
            if matched is None:
                matched = _opt_int(totals.get("matched"))
            if no_oracle is None:
                no_oracle = _opt_int(totals.get("noOracle"))
            if volatile is None:
                volatile = _opt_int(totals.get("volatile"))
        if mismatched is None:
            mismatched = len(mismatches)
        if matched is None and checked is not None and mismatched is not None:
            matched = max(0, checked - mismatched)

    warnings: list[str] = []
    seen_w: set[str] = set()
    sources: list[dict[str, Any]] = [parsed]
    if target_file is not None:
        sources.append(target_file)
        if isinstance(target_file.get("calc"), dict):
            sources.append(target_file["calc"])
        if isinstance(target_file.get("roundtrip"), dict):
            sources.append(target_file["roundtrip"])
    for src in sources:
        for key in ("warnings", "import_warnings", "dropped_extensions", "skipped_extensions", "notices"):
            items = src.get(key)
            if isinstance(items, list):
                for item in items:
                    msg = str(item).strip()
                    if msg and msg not in seen_w:
                        seen_w.add(msg)
                        warnings.append(msg)

    return {
        "opened": opened,
        "formula_cells": formula_cells,
        "checked": checked,
        "matched": matched,
        "mismatched": mismatched if mismatched is not None else len(mismatches),
        "no_oracle": no_oracle,
        "volatile": volatile,
        "functions": functions,
        "mismatches": mismatches,
        "warnings": warnings,
        "totals": dict(totals) if totals is not None else None,
    }


_GRIDCRAFT_CHECK_MAX_REPORT = 100000


def run_gridcraft_check(
    candidate_path: Path,
    *,
    gridcraft_bin: str | None = None,
    timeout: int = 120,
    max_report: int = _GRIDCRAFT_CHECK_MAX_REPORT,
    strip_full_calc_on_load: bool = False,
) -> dict[str, Any] | None:
    """Run ``gridcraft-cli check <candidate> --json --max-report <N>`` as second independent recalc engine."""
    gc_bin = gridcraft_bin if gridcraft_bin is not None else model_edit.find_gridcraft_cli()
    if not gc_bin:
        return None
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    target_path = candidate_path
    try:
        if strip_full_calc_on_load:
            try:
                tmp_ctx = tempfile.TemporaryDirectory(prefix="gc_check_")
                tmp_copy = Path(tmp_ctx.name) / candidate_path.name
                shutil.copyfile(candidate_path, tmp_copy)
                model_xlsx_hooks.set_full_calc_on_load(tmp_copy, False)
                target_path = tmp_copy
            except (OSError, zipfile.BadZipFile, etree.XMLSyntaxError):
                target_path = candidate_path
        try:
            proc = subprocess.run(
                [gc_bin, "check", str(target_path), "--json", "--max-report", str(int(max_report))],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        parsed = _parse_json_object_from_text(proc.stdout or "")
        if parsed is None:
            return None
        summary = _summarize_gridcraft_check_payload(parsed, candidate_path=target_path)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
    extra_warnings = model_edit._extract_gridcraft_warnings("", proc.stderr or "")
    all_warnings = list(dict.fromkeys([*summary["warnings"], *extra_warnings]))
    return {
        "status": "ok",
        "returncode": int(proc.returncode),
        "opened": summary["opened"],
        "formula_cells": summary["formula_cells"],
        "checked": summary["checked"],
        "matched": summary["matched"],
        "mismatched": summary["mismatched"],
        "no_oracle": summary["no_oracle"],
        "volatile": summary["volatile"],
        "functions": summary["functions"],
        "mismatches": summary["mismatches"],
        "warnings": all_warnings,
        "totals": summary["totals"],
    }
_NAME_TOKEN_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_.]{1,})\b")
_EXCEL_BUILTIN_FUNCS = frozenset({
    "SUM", "AVERAGE", "AVG", "MIN", "MAX", "IF", "IFERROR", "IFNA", "AND", "OR", "NOT",
    "ABS", "ROUND", "ROUNDUP", "ROUNDDOWN", "INT", "MOD", "SQRT", "POWER", "LN", "LOG",
    "EXP", "COUNT", "COUNTA", "COUNTIF", "SUMIF", "SUMIFS", "SUBTOTAL", "INDEX", "MATCH",
    "VLOOKUP", "HLOOKUP", "XLOOKUP", "OFFSET", "INDIRECT", "CHOOSE", "NPV", "IRR", "XIRR",
    "TRUE", "FALSE", "NA", "ISNA", "ISERROR", "ISBLANK", "ISNUMBER", "TEXT", "VALUE",
    "LEFT", "RIGHT", "MID", "LEN", "CONCAT", "CONCATENATE", "TODAY", "NOW", "YEAR", "MONTH",
})


def _unit_tolerance(unit_scale: float, benchmark_abs: float = 0.0) -> float:
    """Adaptive tolerance per §8.7."""
    if unit_scale >= 1e9:
        unit_tol = 0.002
    elif unit_scale >= 1e8:
        unit_tol = 0.02
    elif unit_scale >= 1e6:
        unit_tol = 1.0
    elif unit_scale >= 1e3:
        unit_tol = 10.0
    else:
        unit_tol = 1.0
    return max(unit_tol, 1e-4 * abs(float(benchmark_abs)))


def _add_finding(
    findings: list[dict[str, Any]],
    check_id: str,
    severity_class: str,
    message: str,
    *,
    sheet: str | None = None,
    cell: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    findings.append(
        {
            "check_id": check_id,
            "severity_class": severity_class,
            "sheet": sheet,
            "cell": cell,
            "message": message,
            "details": details or {},
        }
    )


def _norm_formula(expr: str | None) -> str:
    if not expr:
        return ""
    s = str(expr).strip()
    return s if s.startswith("=") else "=" + s


def _num_close(a: Any, b: Any, rel_tol: float = 1e-9, abs_tol: float = 1e-9) -> bool:
    if a is None and b is None:
        return True
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= max(abs_tol, rel_tol * max(abs(float(a)), abs(float(b))))
    return str(a) == str(b)


def _load_insert_module() -> Any:
    p = model_edit._locate_xlsx_script("insert.py")
    spec = importlib.util.spec_from_file_location("_dalton_insert_shift_mod", p)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load insert.py from {p}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_dalton_insert_shift_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_insert_shift_class() -> Any:
    return _load_insert_module().Shift


def _expected_non_target_sheet_xml_map(
    true_base_p: Path,
    target_ops: list[dict[str, Any]],
    non_target_sheets: list[str],
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """Return ``(sheet_xml_by_name, expected_package_payload)`` for non-target sheets after replaying ``target_ops``."""
    if not target_ops:
        _, base_payload = model_xlsx_hooks._read_package(true_base_p)
        base_parts = model_xlsx_hooks._sheet_parts(base_payload)
        return (
            {sh: base_payload[base_parts[sh]] for sh in non_target_sheets if sh in base_parts and base_parts[sh] in base_payload},
            base_payload,
        )

    insert_mod = _load_insert_module()
    pkg = insert_mod.Package(true_base_p)
    for op in target_ops:
        kind = op.get("op")
        target_sheet = str(op.get("sheet") or "")
        if target_sheet not in pkg.sheets:
            continue
        count = int(op.get("count", 1))
        if kind in ("insert_columns", "delete_columns"):
            axis = "column"
            at_val = (
                column_index_from_string(str(op["at"]))
                if isinstance(op["at"], str) and not str(op["at"]).isdigit()
                else int(op["at"])
            )
            delete = kind == "delete_columns"
        elif kind in ("insert_rows", "delete_rows"):
            axis = "row"
            at_val = int(op["at"])
            delete = kind == "delete_rows"
        else:
            continue
        copy_from_raw = op.get("copy_style_from")
        copy_from: int | None = None
        if copy_from_raw is not None and not delete:
            copy_from = (
                column_index_from_string(str(copy_from_raw))
                if axis == "column" and isinstance(copy_from_raw, str) and not str(copy_from_raw).isdigit()
                else int(copy_from_raw)
            )
        rep: dict[str, Any] = {
            "cells_shifted": 0,
            "formulas_rewritten": 0,
            "names_rewritten": 0,
            "charts_rewritten": 0,
            "warnings": [],
        }
        editor = insert_mod.Editor(pkg, target_sheet, axis, at_val, count, delete, copy_from, rep)
        editor.run()
        buf = io.BytesIO()
        pkg.write(buf, pkg.payload())
        buf.seek(0)
        pkg = insert_mod.Package(buf)

    exp_payload = pkg.payload()
    exp_parts = model_xlsx_hooks._sheet_parts(exp_payload)
    return (
        {sh: exp_payload[exp_parts[sh]] for sh in non_target_sheets if sh in exp_parts and exp_parts[sh] in exp_payload},
        exp_payload,
    )


def _replay_formula_through_ops(
    formula_text: str,
    context_sheet: str,
    all_sheets: list[str],
    ops: list[dict[str, Any]],
) -> str:
    """Replay structural ops through ``insert.py:Shift.formula`` (exact §8.7 C14 rule)."""
    if not ops or not formula_text:
        return _norm_formula(formula_text)
    Shift = _load_insert_shift_class()
    body = formula_text[1:] if formula_text.startswith("=") else formula_text
    sheet_map = {s: f"xl/worksheets/sheet{i + 1}.xml" for i, s in enumerate(all_sheets)}
    for op in ops:
        kind = op.get("op")
        target_sheet = op.get("sheet")
        count = int(op.get("count", 1))
        if kind in ("insert_columns", "delete_columns"):
            axis = "column"
            at_val = (
                column_index_from_string(str(op["at"]))
                if isinstance(op["at"], str) and not str(op["at"]).isdigit()
                else int(op["at"])
            )
            delete = kind == "delete_columns"
        elif kind in ("insert_rows", "delete_rows"):
            axis = "row"
            at_val = int(op["at"])
            delete = kind == "delete_rows"
        else:
            continue
        shifter = Shift(target_sheet, sheet_map, axis, at_val, count, delete)
        body = shifter.formula(body, context_sheet)
    return "=" + body


def _expand_defined_names_and_refs(
    expr: str,
    current_sheet: str,
    defined_names: list[dict[str, str]],
    *,
    tables: dict[str, dict[str, Any]] | None = None,
) -> tuple[set[tuple[str, str]], list[tuple[str, int, int, int, int]], bool]:
    """Return ``(direct_refs, range_rects, has_dynamic_ref)`` after expanding defined names & tables."""
    refs, rects, _, has_dyn = model_fingerprint.expand_defined_names_in_expr(
        expr, current_sheet, defined_names, tables=tables
    )
    return refs, rects, has_dyn


def _build_full_dependency_graph(
    cand_fp: dict[str, Any],
) -> tuple[
    dict[tuple[str, str], set[tuple[str, str]]],
    dict[tuple[str, str], list[tuple[str, int, int, int, int]]],
    dict[tuple[str, str], str],
]:
    """Build workbook-wide cell & range dependency graph (expanding defined_names + tables) & dynamic-ref map."""
    defined_names = cand_fp.get("defined_names") or []
    tables = cand_fp.get("tables") or {}
    graph: dict[tuple[str, str], set[tuple[str, str]]] = {}
    rect_graph: dict[tuple[str, str], list[tuple[str, int, int, int, int]]] = {}
    dynamic_cells: dict[tuple[str, str], str] = {}

    for sh_name, sh_data in (cand_fp.get("sheets") or {}).items():
        for coord, cmeta in (sh_data.get("cells") or {}).items():
            if cmeta.get("category") != "formula":
                continue
            f_txt = cmeta.get("formula") or ""
            refs, rects, has_dyn = _expand_defined_names_and_refs(
                f_txt, sh_name, defined_names, tables=tables
            )
            node = (sh_name, coord.upper())
            graph[node] = refs
            if rects:
                rect_graph[node] = rects
            if has_dyn:
                dynamic_cells[node] = f_txt
    return graph, rect_graph, dynamic_cells


def _rect_hits_targets(
    rects: list[tuple[str, int, int, int, int]],
    target_coords_by_sheet: dict[str, list[tuple[int, int, str]]],
) -> tuple[str, str] | None:
    for rsh, r1, c1, r2, c2 in rects:
        for tr, tc, tcoord in target_coords_by_sheet.get(rsh, ()):
            if r1 <= tr <= r2 and c1 <= tc <= c2:
                return (rsh, tcoord)
    return None


def _index_target_coords(targets: set[tuple[str, str]]) -> dict[str, list[tuple[int, int, str]]]:
    idx: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    for sh, coord in targets:
        try:
            col_s, row_i = coordinate_from_string(coord.upper())
            col_i = column_index_from_string(col_s)
            idx[sh].append((row_i, col_i, coord.upper()))
        except Exception:
            continue
    return idx


def _reaches_any(
    start: tuple[str, str],
    targets: set[tuple[str, str]],
    graph: dict[tuple[str, str], set[tuple[str, str]]],
    rect_graph: dict[tuple[str, str], list[tuple[str, int, int, int, int]]] | None = None,
    target_index: dict[str, list[tuple[int, int, str]]] | None = None,
) -> tuple[str, str] | None:
    """BFS through formula cell & range dependencies to check if ``start`` reaches any node in ``targets``."""
    if not targets:
        return None
    t_idx = target_index if target_index is not None else (_index_target_coords(targets) if rect_graph else None)
    if rect_graph and t_idx and start in rect_graph:
        hit = _rect_hits_targets(rect_graph[start], t_idx)
        if hit is not None:
            return hit

    seen: set[tuple[str, str]] = {start}
    queue = list(graph.get(start, ()))
    while queue:
        cur = queue.pop(0)
        if cur in targets:
            return cur
        if cur in seen:
            continue
        seen.add(cur)
        if rect_graph and t_idx and cur in rect_graph:
            hit = _rect_hits_targets(rect_graph[cur], t_idx)
            if hit is not None:
                return hit
        for nxt in graph.get(cur, ()):
            if nxt not in seen:
                queue.append(nxt)
    return None


def _target_sheets_for_ticker(fp: dict[str, Any], ticker: str) -> set[str]:
    tk = ticker.strip().upper()
    targets: set[str] = set()
    for entry in fp.get("sheet_order") or []:
        tag = entry.get("company_tag")
        if tag is None or str(tag).upper() == tk:
            targets.add(entry["name"])
    return targets


def _non_target_company_sheets(fp: dict[str, Any], ticker: str) -> list[str]:
    tk = ticker.strip().upper()
    out: list[str] = []
    for entry in fp.get("sheet_order") or []:
        tag = entry.get("company_tag")
        if tag is not None and str(tag).upper() != tk:
            out.append(entry["name"])
    return out


def _next_fq(year: int, quarter: int) -> tuple[int, int]:
    return (year + 1, 1) if quarter == 4 else (year, quarter + 1)


def _quarter_fy_fq(meta: dict[str, Any], fy_end_month: int) -> tuple[int, int]:
    if meta.get("fiscal_year") and meta.get("fiscal_quarter"):
        return int(meta["fiscal_year"]), int(meta["fiscal_quarter"])
    return model_fingerprint.quarter_to_fiscal_year(
        int(meta["year"]),
        int(meta["quarter"]),
        fy_end_month,
        is_fiscal_labeled=bool(meta.get("is_fiscal_labeled", False)),
        end_month=meta.get("end_month"),
    )


def _check_period_sequence(
    cols: dict[str, dict[str, Any]],
    *,
    fy_end_month: int = 12,
) -> dict[str, Any]:
    """Analyze forecast annual & quarterly coverage from the latest actual quarter (Prompt R3 #6 / Codex #7)."""
    has_any_q = any(m.get("kind") == "quarter" for m in cols.values())
    act_ann_years = sorted({
        int(m["year"]) for m in cols.values()
        if m.get("kind") == "annual" and not m.get("is_forecast") and m.get("year")
    })
    fc_ann_years = sorted({
        int(m["year"]) for m in cols.values()
        if m.get("kind") == "annual" and m.get("is_forecast") and m.get("year")
    })
    act_q = sorted({
        _quarter_fy_fq(m, fy_end_month)
        for m in cols.values()
        if m.get("kind") == "quarter" and not m.get("is_forecast") and m.get("year") and m.get("quarter")
    })
    fc_q = sorted({
        _quarter_fy_fq(m, fy_end_month)
        for m in cols.values()
        if m.get("kind") == "quarter" and m.get("is_forecast") and m.get("year") and m.get("quarter")
    })

    non_consec_ann = [
        (fc_ann_years[i], fc_ann_years[i + 1])
        for i in range(len(fc_ann_years) - 1)
        if fc_ann_years[i + 1] != fc_ann_years[i] + 1
    ]
    skipped_q: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for i in range(len(fc_q) - 1):
        if fc_q[i + 1] != _next_fq(fc_q[i][0], fc_q[i][1]):
            skipped_q.append((fc_q[i], fc_q[i + 1]))

    # Compute required full forecast interval starting immediately after the latest actual quarter:
    # - Quarterly: remaining quarters of current FY (if any) + all 4 quarters of next FY (through (last_ay + 1, 4))
    # - Annual: 3 complete forecast FYs starting at start_y ([start_y, start_y + 1, start_y + 2])
    expected_fc_q: list[tuple[int, int]] = []
    expected_fc_ann: list[int] = []
    if has_any_q and act_q:
        last_ay, last_aq = act_q[-1]
        cur = _next_fq(last_ay, last_aq)
        end_q = (last_ay + 1, 4)
        while cur <= end_q:
            expected_fc_q.append(cur)
            cur = _next_fq(cur[0], cur[1])
        start_y = expected_fc_q[0][0]
        expected_fc_ann = [start_y, start_y + 1, start_y + 2]
    elif has_any_q and fc_q:
        start_y = fc_q[0][0]
        cur = fc_q[0]
        end_q = (start_y + 1, 4)
        while cur <= end_q:
            expected_fc_q.append(cur)
            cur = _next_fq(cur[0], cur[1])
        expected_fc_ann = [start_y, start_y + 1, start_y + 2]
    elif act_ann_years:
        start_y = act_ann_years[-1] + 1
        expected_fc_ann = [start_y, start_y + 1, start_y + 2]

    fc_q_set = set(fc_q)
    fc_ann_set = set(fc_ann_years)
    missing_fc_q = [q for q in expected_fc_q if q not in fc_q_set]
    missing_fc_ann = [y for y in expected_fc_ann if y not in fc_ann_set]
    q_span_short = bool(expected_fc_q and expected_fc_q[-1] not in fc_q_set)

    return {
        "has_any_q": has_any_q,
        "act_q": act_q,
        "fc_ann_years": fc_ann_years,
        "fc_q": fc_q,
        "expected_fc_q": expected_fc_q,
        "expected_fc_ann": expected_fc_ann,
        "missing_fc_q": missing_fc_q,
        "missing_fc_ann": missing_fc_ann,
        "zero_fc_q": has_any_q and len(fc_q) == 0,
        "ann_span_short": len(fc_ann_years) < 3 or bool(missing_fc_ann),
        "non_consec_ann": non_consec_ann,
        "skipped_q": skipped_q,
        "q_span_short": q_span_short,
    }


_C08_RATIO_LABEL_RE = re.compile(
    r"\b(?:margin|growth|yoy|qoq|rate|ratio)\b",
    re.IGNORECASE,
)


def _fmt_category(num_fmt: str | None) -> str:
    s = str(num_fmt or "General").strip()
    if not s or s.lower() == "general" or s == "@":
        return "general"
    if "%" in s:
        return "percent"
    if re.search(r'(?:"\s*x"|\\x|\bx\b)', s, re.IGNORECASE):
        return "multiple"
    if any(ch in s for ch in ("0", "#")):
        return "number"
    return "other"


def _format_percent_display(val: float, num_fmt: str | None) -> str:
    """Format a stored numeric value as its Excel percentage display string (e.g. -2.2 -> '-220.0%')."""
    fmt = str(num_fmt or "").split(";", 1)[0]
    m = re.search(r"\.(0+)%", fmt)
    if m:
        decimals = len(m.group(1))
    elif re.search(r"0%", fmt):
        decimals = 0
    else:
        decimals = 1
    return f"{float(val) * 100.0:.{decimals}f}%"


_COMPARISON_LABEL_RE = re.compile(
    r"(?:\b(?:beat|miss|beat\s*/\s*miss|vs\.?\s*(?:cons(?:ensus)?|street|est(?:imate)?s?|market)|diff(?:erence)?|delta|var(?:iance)?|spread|surprise|gap|above\s*/\s*below)\b|差异|偏差|对比|较一致预期|较市场预期|较预期|超预期|低于预期)",
    re.IGNORECASE,
)


def _is_meta_sheet(sheet_name: str) -> bool:
    low = sheet_name.lower()
    return any(k in low for k in ("readme", "changelog"))


def _has_text_comparison_result(c_cell: dict[str, Any]) -> bool:
    """Return True when a formula cell's cached value itself is non-empty, non-error text."""
    cv = c_cell.get("cached_value")
    if isinstance(cv, str):
        s = cv.strip()
        return bool(s) and not s.startswith("#")
    return False


def _collect_consensus_comparison_nodes(
    cand_fp: dict[str, Any],
    target_sheets: set[str],
    snapshot_nodes: set[tuple[str, str]],
    dep_graph: dict[tuple[str, str], set[tuple[str, str]]],
    rect_graph: dict[tuple[str, str], list[tuple[str, int, int, int, int]]],
    snap_target_idx: dict[str, list[tuple[int, int, str]]],
) -> set[tuple[str, str]]:
    """Identify formula cells whose role is a consensus comparison output (Beat/Miss, vs Consensus, Diff/Surprise).

    Primary role signals (no formula-shape restriction; `+`/`*` scaling allowed):
    - Row label or active column header matches whole-word comparison terms (Beat/Miss, vs Consensus/Street,
      Diff/Delta/Variance/Surprise, 差异/偏差, etc.), OR
    - Cell's cached value itself is non-empty, non-error text.
    Safety guards:
    - Financial statement result anchors (`result_rows`) are never exempted by row label alone.
    - Upstream precedents include both a consensus snapshot cell and a non-snapshot House cell
      (walking both direct cell refs and range refs in `rect_graph`).
    - Downstream dependents on non-meta sheets consist solely of other comparison nodes
      (never feeds a House forecast, driver, or financial statement result).
    """
    if not snapshot_nodes:
        return set()

    # Precompute stored cell coordinates per sheet (for expanding range refs in rect_graph)
    sheet_cell_coords: dict[str, list[tuple[int, int, str]]] = {}
    for sh_n, sh_d in (cand_fp.get("sheets") or {}).items():
        coords_list: list[tuple[int, int, str]] = []
        for crd in (sh_d.get("cells") or ()):
            try:
                cs, ri = coordinate_from_string(crd.upper())
                coords_list.append((ri, column_index_from_string(cs), crd.upper()))
            except Exception:
                continue
        sheet_cell_coords[sh_n] = coords_list

    # Precompute reverse dependencies (both direct edges and range edges)
    reverse_deps: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for src, dsts in dep_graph.items():
        for dst in dsts:
            reverse_deps[dst].add(src)
    rects_by_target_sheet: dict[str, list[tuple[tuple[str, str], int, int, int, int]]] = defaultdict(list)
    for src, rects in rect_graph.items():
        for rsh, r1, c1, r2, c2 in rects:
            rects_by_target_sheet[rsh].append((src, r1, c1, r2, c2))

    # Cache whether a node reaches any snapshot node
    reaches_snap_cache: dict[tuple[str, str], bool] = {}

    def _reaches_snap(n: tuple[str, str]) -> bool:
        if n in snapshot_nodes:
            return True
        if n not in reaches_snap_cache:
            reaches_snap_cache[n] = (
                _reaches_any(n, snapshot_nodes, dep_graph, rect_graph, snap_target_idx) is not None
            )
        return reaches_snap_cache[n]

    def _expand_node_precedents(u: tuple[str, str]) -> list[tuple[str, str]]:
        out = list(dep_graph.get(u, ()))
        for rsh, r1, c1, r2, c2 in rect_graph.get(u, ()):
            for tr, tc, tcoord in sheet_cell_coords.get(rsh, ()):
                if r1 <= tr <= r2 and c1 <= tc <= c2:
                    out.append((rsh, tcoord))
        return out

    # Cache whether a node reaches any non-snapshot (House) cell on a non-meta sheet
    reaches_house_cache: dict[tuple[str, str], bool] = {}

    def _reaches_house(n: tuple[str, str]) -> bool:
        if n in reaches_house_cache:
            return reaches_house_cache[n]
        seen: set[tuple[str, str]] = {n}
        queue = _expand_node_precedents(n)
        found = False
        while queue:
            cur = queue.pop(0)
            if cur in snapshot_nodes or _is_meta_sheet(cur[0]):
                continue
            if not _reaches_snap(cur):
                found = True
                break
            if cur in seen:
                continue
            seen.add(cur)
            for nxt in _expand_node_precedents(cur):
                if nxt not in seen:
                    queue.append(nxt)
        reaches_house_cache[n] = found
        return found

    candidates: set[tuple[str, str]] = set()
    for sh_name in target_sheets:
        if _is_meta_sheet(sh_name):
            continue
        sh_data = (cand_fp.get("sheets") or {}).get(sh_name)
        if not sh_data:
            continue
        anchors = sh_data.get("semantic_anchors") or {}
        lim = sh_data.get("line_item_map") or {}
        sh_cells = sh_data.get("cells") or {}
        result_rows = {
            r for r in (
                anchors.get("total_revenue_row"),
                anchors.get("gross_profit_row"),
                anchors.get("operating_income_row"),
                anchors.get("net_income_row"),
                anchors.get("eps_row"),
            )
            if r is not None
        }
        # Group stored cells by row to derive row labels and active column headers (reset on blank rows)
        rows_cells: dict[int, list[tuple[str, int, dict[str, Any]]]] = defaultdict(list)
        row_label_cache: dict[int, str] = {}
        for crd_l, cm_l in sh_cells.items():
            try:
                cs_l, r_l = coordinate_from_string(crd_l.upper())
                ci_l = column_index_from_string(cs_l)
            except Exception:
                continue
            rows_cells[r_l].append((cs_l, ci_l, cm_l))
            if cm_l.get("category") == "label":
                cv_l = cm_l.get("cached_value")
                if isinstance(cv_l, str) and cv_l.strip():
                    prev_l = row_label_cache.get(r_l, "")
                    row_label_cache[r_l] = f"{prev_l} | {cv_l.strip()}" if prev_l else cv_l.strip()

        # Track active column headers per row (e.g. "Diff", "Diff %" on vs Consensus or side-by-side tables)
        col_hdr_for: dict[tuple[int, str], str] = {}
        active_col_hdr: dict[str, str] = {}
        prev_r = -1
        for r_l in sorted(rows_cells):
            if prev_r >= 0 and r_l > prev_r + 1:
                active_col_hdr = {}
            prev_r = r_l
            entries = rows_cells[r_l]
            has_formula = False
            has_non_year_num = False
            label_cols: dict[str, str] = {}
            max_label_ci = 0
            for cs_l, ci_l, cm_l in entries:
                cat = cm_l.get("category")
                if cat == "formula":
                    has_formula = True
                elif cat == "input":
                    cv = cm_l.get("cached_value")
                    if isinstance(cv, (int, float)) and not isinstance(cv, bool):
                        if not (1990 <= cv <= 2100 and float(cv).is_integer()):
                            has_non_year_num = True
                else:
                    cv = cm_l.get("cached_value")
                    if isinstance(cv, str) and cv.strip():
                        label_cols[cs_l] = cv.strip()
                        if ci_l > max_label_ci:
                            max_label_ci = ci_l
                    elif isinstance(cv, (int, float)) and not isinstance(cv, bool):
                        if not (1990 <= cv <= 2100 and float(cv).is_integer()):
                            has_non_year_num = True
            if not has_formula and not has_non_year_num and label_cols:
                if len(label_cols) == 1 and max_label_ci <= 2:
                    # Single-cell section title banner resets column headers from any prior table
                    active_col_hdr = {}
                else:
                    active_col_hdr = dict(label_cols)
                continue
            for cs_l, _ci_l, _cm_l in entries:
                if cs_l in active_col_hdr:
                    col_hdr_for[(r_l, cs_l)] = active_col_hdr[cs_l]

        for coord, c_cell in sh_cells.items():
            if c_cell.get("category") != "formula":
                continue
            cu = coord.upper()
            col_s, row_i = coordinate_from_string(cu)
            node = (sh_name, cu)
            if node in snapshot_nodes:
                continue
            row_lbl = str((lim.get(str(row_i)) or {}).get("label") or row_label_cache.get(row_i) or "")
            col_lbl = col_hdr_for.get((row_i, col_s), "")
            has_comp_row_label = bool(row_lbl and _COMPARISON_LABEL_RE.search(row_lbl))
            has_comp_col_label = bool(col_lbl and _COMPARISON_LABEL_RE.search(col_lbl))
            if row_i in result_rows and not has_comp_col_label:
                continue
            has_text_verdict = _has_text_comparison_result(c_cell)
            if not (has_comp_row_label or has_comp_col_label or has_text_verdict):
                continue
            if _reaches_snap(node) and _reaches_house(node):
                candidates.add(node)

    if not candidates:
        return set()

    # Expand range-based reverse dependents only for candidate nodes
    cand_dependents: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for node in candidates:
        deps = set(reverse_deps.get(node, ()))
        sh_n, crd = node
        try:
            col_s, row_i = coordinate_from_string(crd)
            col_i = column_index_from_string(col_s)
            for src, r1, c1, r2, c2 in rects_by_target_sheet.get(sh_n, ()):
                if r1 <= row_i <= r2 and c1 <= col_i <= c2:
                    deps.add(src)
        except Exception:
            pass
        cand_dependents[node] = deps

    # Fixed-point pruning: drop any candidate that feeds a non-candidate cell on a non-meta sheet
    changed = True
    while changed:
        changed = False
        for node in list(candidates):
            for dep in cand_dependents.get(node, ()):
                if _is_meta_sheet(dep[0]):
                    continue
                if dep not in candidates:
                    candidates.discard(node)
                    changed = True
                    break
    return candidates


def _extract_snapshot_entries(
    cand_fp: dict[str, Any],
    cm: dict[str, Any],
) -> tuple[set[tuple[str, str]], list[dict[str, Any]]]:
    """Build snapshot node set strictly from candidate fingerprint and round-written snapshot coords."""
    snapshot_nodes: set[tuple[str, str]] = set()
    snapshot_entries: list[dict[str, Any]] = []

    for sh_name, sh_data in (cand_fp.get("sheets") or {}).items():
        snap_coords = set((sh_data.get("semantic_anchors") or {}).get("consensus_snapshot_cells") or ())
        snap_coords.update(c.upper() for c in (cm["consensus_snapshot_cells"].get(sh_name) or ()))
        if not snap_coords:
            continue

        cells = sh_data.get("cells") or {}
        # Detect period / metric / source / date columns per header row on this sheet
        row_hdrs: dict[int, dict[str, int]] = {}
        max_r = max((coordinate_from_string(c)[1] for c in cells), default=1)
        for r in range(1, max_r + 1):
            hdr_cols: dict[str, int] = {}
            for coord, cmeta in cells.items():
                cs, ri = coordinate_from_string(coord)
                if ri != r:
                    continue
                v = cmeta.get("cached_value")
                if not isinstance(v, str) or not v.strip():
                    continue
                vl = " ".join(v.strip().lower().split())
                ci = column_index_from_string(cs)
                if "period_col" not in hdr_cols and any(k in vl for k in ("period", "期间", "fiscal", "quarter")):
                    hdr_cols["period_col"] = ci
                elif "metric_col" not in hdr_cols and any(k in vl for k in ("metric", "line item", "item", "指标", "科目", "项目")):
                    hdr_cols["metric_col"] = ci
                elif "source_col" not in hdr_cols and any(k in vl for k in ("source", "来源")):
                    hdr_cols["source_col"] = ci
                elif "date_col" not in hdr_cols and any(k in vl for k in ("as-of", "as of", "date", "日期")):
                    hdr_cols["date_col"] = ci
            if "period_col" in hdr_cols and "metric_col" in hdr_cols:
                row_hdrs[r] = hdr_cols
        sorted_hdr_rows = sorted(row_hdrs)

        for sc in sorted(snap_coords):
            scu = sc.upper()
            node = (sh_name, scu)
            snapshot_nodes.add(node)
            cmeta = cells.get(scu) or {}
            cv = cmeta.get("cached_value")
            if not (isinstance(cv, (int, float)) and not isinstance(cv, bool)):
                continue
            _, row_i = coordinate_from_string(scu)
            # Find nearest preceding header row
            active_hdr = None
            for hr in sorted_hdr_rows:
                if hr < row_i:
                    active_hdr = row_hdrs[hr]
            p_norm: str | None = None
            m_key: str | None = None
            has_src_date = True
            if active_hdr:
                p_raw = cells.get(f"{get_column_letter(active_hdr['period_col'])}{row_i}", {}).get("cached_value")
                m_raw = cells.get(f"{get_column_letter(active_hdr['metric_col'])}{row_i}", {}).get("cached_value")
                if p_raw:
                    parsed_p = model_fingerprint.parse_period_header(p_raw)
                    p_norm = (parsed_p["normalized"] if parsed_p else str(p_raw).strip()).upper()
                if m_raw:
                    m_key = model_consensus._normalize_metric_key(str(m_raw))
                if "source_col" in active_hdr and "date_col" in active_hdr:
                    sv = str(cells.get(f"{get_column_letter(active_hdr['source_col'])}{row_i}", {}).get("cached_value") or "").strip()
                    dv = str(cells.get(f"{get_column_letter(active_hdr['date_col'])}{row_i}", {}).get("cached_value") or "").strip()
                    has_src_date = bool(sv and dv)
            snapshot_entries.append(
                {
                    "node": node,
                    "value": float(cv),
                    "period_norm": p_norm,
                    "metric_key": m_key,
                    "has_src_date": has_src_date,
                }
            )
    return snapshot_nodes, snapshot_entries


def _has_reconcile_note(text: str) -> bool:
    if not text:
        return False
    return bool(
        re.search(
            r"(?:restricted|time\s+deposit|short[\-\s]?term\s+inv|reconcil|bridge|offset|buyback|repurchase|sbc|dilut|受限|定期|调节|桥接|抵销|回购|增发|激励)",
            text,
            re.IGNORECASE,
        )
    )


def _cell_is_error(c_cell: dict[str, Any] | None) -> bool:
    if not c_cell:
        return False
    if c_cell.get("cached_t") == "e":
        return True
    cv = c_cell.get("cached_value")
    return isinstance(cv, str) and bool(cv in _EXCEL_ERRORS or _ERROR_SHAPE.match(cv))


def _formula_has_ref_literal(f_txt: str | None) -> bool:
    if not f_txt:
        return False
    return "#REF!" in model_fingerprint._EXCEL_STR_RE.sub('""', str(f_txt)).upper()


def _is_ratio_row_or_cell(
    row_meta: dict[str, Any],
    c_cell: dict[str, Any] | None,
    b_cell: dict[str, Any] | None,
    b_row_meta: dict[str, Any] | None = None,
) -> bool:
    for rm in (row_meta, b_row_meta):
        if not rm:
            continue
        if rm.get("row_type") == "ratio" or rm.get("formula_hint_type") == "ratio" or rm.get("has_ratio_formula"):
            return True
        nf = rm.get("num_fmt")
        if nf and model_fingerprint._RATIO_FMT_RE.search(str(nf)):
            return True
    for cell_d in (c_cell, b_cell):
        if not cell_d:
            continue
        nf = (cell_d.get("role_norm") or {}).get("num_fmt")
        if nf and model_fingerprint._RATIO_FMT_RE.search(str(nf)):
            return True
    if b_cell and model_fingerprint.is_ratio_formula(b_cell.get("formula")):
        return True
    return False


def _baseline_has_peer_hist_actual_inputs(
    b_sh: dict[str, Any] | None,
    b_row_i: int,
    col_kind: str,
) -> bool:
    if not b_sh or col_kind not in ("annual", "quarter"):
        return False
    b_lim = b_sh.get("line_item_map") or {}
    b_rm = b_lim.get(str(b_row_i)) or {}
    if b_rm.get("row_type") == "ratio" or b_rm.get("formula_hint_type") == "ratio" or b_rm.get("has_ratio_formula"):
        return False
    if b_rm.get("num_fmt") and model_fingerprint._RATIO_FMT_RE.search(str(b_rm["num_fmt"])):
        return False
    if "hist_actual_input_kinds" in b_rm:
        return col_kind in (b_rm.get("hist_actual_input_kinds") or ())
    b_cols = (b_sh.get("period_axis") or {}).get("columns") or {}
    b_cells = b_sh.get("cells") or {}
    for bc, bm in b_cols.items():
        if bm.get("kind") != col_kind or bm.get("is_forecast"):
            continue
        cell_d = b_cells.get(f"{bc}{b_row_i}")
        if cell_d and cell_d.get("category") == "input":
            nf = str((cell_d.get("role_norm") or {}).get("num_fmt") or "")
            if not model_fingerprint._RATIO_FMT_RE.search(nf):
                return True
    return False


def _is_cell_blank(c_cells: dict[str, dict[str, Any]], coord_u: str) -> bool:
    d = c_cells.get(coord_u)
    return d is None or (d.get("formula") is None and d.get("cached_value") is None)


def _cell_refs_target(
    c_cells: dict[str, dict[str, Any]],
    dep_coord_u: str,
    sh_name: str,
    target_coord_u: str,
) -> bool:
    d_cell = c_cells.get(dep_coord_u)
    if not d_cell or d_cell.get("category") != "formula" or not d_cell.get("formula"):
        return False
    dep_refs = model_fingerprint.extract_formula_refs(str(d_cell["formula"]), sh_name)
    return any(rsh == sh_name and rc.upper() == target_coord_u for rsh, rc in dep_refs)


def _extract_same_col_sum_deps(
    expr: str | None,
    sh_name: str,
    col_s: str,
    row_i: int,
) -> list[str]:
    """Return unique same-column dependency coords if ``expr`` is a same-column SUM/SUBTOTAL or ``+`` aggregation."""
    if not expr:
        return []
    up = str(expr).upper()
    if "/" in up or "*" in up:
        return []
    col_u = col_s.upper()
    refs = model_fingerprint.extract_formula_refs(expr, sh_name)
    if len(refs) < 2:
        return []
    deps: list[str] = []
    seen: set[str] = set()
    for rsh, rcoord in refs:
        if rsh != sh_name:
            return []
        rc_col, rc_row = coordinate_from_string(rcoord.upper())
        if rc_col.upper() != col_u or rc_row == row_i:
            return []
        cu = rcoord.upper()
        if cu not in seen:
            seen.add(cu)
            deps.append(cu)
    if len(deps) < 2:
        return []
    has_sum_fn = bool(re.search(r"(?:SUM|SUBTOTAL)\s*\(", up))
    if has_sum_fn or "+" in up:
        return deps
    return []


def _has_usable_same_col_sum_structure(
    b_formula: str | None,
    sh_name: str,
    old_col_s: str,
    b_row_i: int,
    cand_col_s: str,
    cand_row_i: int,
    cand_coord: str,
    cm: dict[str, Any],
    c_cells: dict[str, dict[str, Any]],
    c_cols: dict[str, dict[str, Any]],
    col_kind: str,
) -> bool:
    """Return True if a non-circular same-column subtotal formula is still usable in ``cand_col_s``.

    1) Baseline formula itself is a same-column SUM/+ aggregation whose mapped candidate details are
       not all blank and do not reverse-reference ``cand_coord``.
    2) A peer historical actual column on this row uses a same-column SUM/+ aggregation whose
       corresponding cells in ``cand_col_s`` are all populated and non-circular.
    """
    cand_col_u = cand_col_s.upper()
    cand_u = cand_coord.upper()

    base_sum_deps = _extract_same_col_sum_deps(b_formula, sh_name, old_col_s, b_row_i)
    if base_sum_deps:
        mapped_deps: list[str] = []
        seen: set[str] = set()
        for dep in base_sum_deps:
            nc = model_edit.map_coord_str(cm, sh_name, dep)
            if not nc:
                continue
            nc_u = nc.upper()
            nc_col, nc_row = coordinate_from_string(nc_u)
            if nc_col.upper() == cand_col_u and nc_row != cand_row_i and nc_u not in seen:
                seen.add(nc_u)
                mapped_deps.append(nc_u)
        if mapped_deps:
            has_reverse = any(_cell_refs_target(c_cells, dep, sh_name, cand_u) for dep in mapped_deps)
            if not has_reverse and any(not _is_cell_blank(c_cells, dep) for dep in mapped_deps):
                return True

    for pc, pm in c_cols.items():
        pc_u = pc.upper()
        if pc_u == cand_col_u or pm.get("kind") != col_kind or pm.get("is_forecast"):
            continue
        pcell = c_cells.get(f"{pc_u}{cand_row_i}")
        if not pcell or pcell.get("category") != "formula" or not pcell.get("formula"):
            continue
        p_sum_deps = _extract_same_col_sum_deps(str(pcell["formula"]), sh_name, pc_u, cand_row_i)
        if not p_sum_deps:
            continue
        target_deps = [f"{cand_col_u}{coordinate_from_string(d)[1]}" for d in p_sum_deps]
        if all(not _is_cell_blank(c_cells, td) for td in target_deps):
            if not any(_cell_refs_target(c_cells, td, sh_name, cand_u) for td in target_deps):
                return True
    return False


def _same_col_deps_missing_or_reversed(
    b_formula: str | None,
    sh_name: str,
    old_col_s: str,
    b_row_i: int,
    cand_col_s: str,
    cand_row_i: int,
    cand_coord: str,
    cm: dict[str, Any],
    c_cells: dict[str, dict[str, Any]],
) -> bool:
    """Return True when baseline same-column dependencies are all blank in candidate or
    form a reverse dependency with cand_coord."""
    if not b_formula:
        return False
    old_col_u = old_col_s.upper()
    cand_col_u = cand_col_s.upper()
    cand_u = cand_coord.upper()
    refs = model_fingerprint.extract_formula_refs(b_formula, sh_name)
    mapped_deps: list[str] = []
    seen: set[str] = set()
    for rsh, rcoord in refs:
        if rsh != sh_name:
            continue
        rc_col, rc_row = coordinate_from_string(rcoord.upper())
        if rc_col.upper() != old_col_u or rc_row == b_row_i:
            continue
        nc = model_edit.map_coord_str(cm, sh_name, rcoord.upper())
        if not nc:
            continue
        nc_u = nc.upper()
        nc_col, nc_row = coordinate_from_string(nc_u)
        if nc_col.upper() == cand_col_u and nc_row != cand_row_i and nc_u not in seen:
            seen.add(nc_u)
            mapped_deps.append(nc_u)
    if not mapped_deps:
        return False

    if all(_is_cell_blank(c_cells, dep) for dep in mapped_deps):
        return True
    return any(_cell_refs_target(c_cells, dep, sh_name, cand_u) for dep in mapped_deps)


def _is_same_row_continuation_formula(
    b_formula: str | None,
    sh_name: str,
    old_col_s: str,
    b_row_i: int,
) -> bool:
    """Return True when baseline formula is a same-row carry-forward assumption (e.g. =BS185, =BT142+0.7%)."""
    if not b_formula:
        return False
    if "*" in b_formula or "/" in b_formula:
        return False
    refs = model_fingerprint.extract_formula_refs(b_formula, sh_name)
    if not refs:
        return False
    old_ci = column_index_from_string(old_col_s.upper())
    for rsh, rcoord in refs:
        if rsh != sh_name:
            return False
        rc_col, rc_row = coordinate_from_string(rcoord.upper())
        if rc_row != b_row_i or column_index_from_string(rc_col.upper()) >= old_ci:
            return False
    return True


_UNRESOLVED_REF_FUNC_RE = re.compile(r"\b(?:INDEX|INDIRECT|OFFSET|CHOOSE|ADDRESS|EVALUATE|VLOOKUP|HLOOKUP|XLOOKUP|LOOKUP|MATCH|XMATCH)\s*\(", re.IGNORECASE)
_SHEET_PREFIX_RE = re.compile(r"(?:'(?:[^']|'')+'|[A-Za-z0-9_.]+)!")


def _has_unresolved_refs(formula: str, sh_name: str) -> bool:
    """True when ``formula`` reads something ``extract_formula_refs`` cannot turn into cells: a defined
    name, a table or external ref, a whole column/row, or a function that picks its reference at run time."""
    cleaned = model_fingerprint._EXCEL_STR_RE.sub('""', formula)
    if "[" in cleaned or _UNRESOLVED_REF_FUNC_RE.search(cleaned):
        return True
    if model_fingerprint._extract_name_tokens(_SHEET_PREFIX_RE.sub("", cleaned).replace("$", "")):
        return True
    _, rects = model_fingerprint.extract_formula_targets(formula, sh_name)
    return any((r2 - r1 + 1) * (c2 - c1 + 1) > 256 for _, r1, c1, r2, c2 in rects)


def _is_positive_amount_formula_user(
    res_coord: str,
    res_row: int,
    res_formula: str,
    cand_u: str,
    sh_name: str,
    c_cells: dict[str, dict[str, Any]],
    c_lim: dict[str, dict[str, Any]],
) -> bool:
    """Return True when ``res_coord`` is an amount/result formula positively computing from ``cand_u``,
    excluding validation/check formulas (e.g. ``=IF(...,"OK","CHECK")``) and ratio rows."""
    res_cell = c_cells.get(res_coord) or {}
    if isinstance(res_cell.get("cached_value"), str):
        return False
    res_rm = c_lim.get(str(res_row)) or {}
    res_lbl = str(res_rm.get("label") or "")
    if _CHECK_ROW_LABEL_RE.search(res_lbl):
        return False
    if _is_ratio_row_or_cell(res_rm, res_cell, None):
        return False
    # Exclude string-returning check formulas such as =IF(ABS(L10-0.18)<0.01,"OK","CHECK")
    if re.search(r'"[^"]*"', res_formula):
        return False
    f_no_str = model_fingerprint._EXCEL_STR_RE.sub('""', res_formula).upper()
    if not any(op in f_no_str for op in ("*", "+", "-", "/")):
        return False
    res_refs = model_fingerprint.extract_formula_refs(res_formula, sh_name)
    return any(rsh == sh_name and rc.upper() == cand_u for rsh, rc in res_refs)


def _check_forecast_driver_input_transition(
    b_formula: str | None,
    sh_name: str,
    old_col_s: str,
    b_row_i: int,
    cand_col_s: str,
    cand_row_i: int,
    cand_coord: str,
    col_meta: dict[str, Any],
    row_meta: dict[str, Any],
    b_row_meta: dict[str, Any],
    b_cell: dict[str, Any],
    is_ratio_row: bool,
    c_cells: dict[str, dict[str, Any]],
    c_lim: dict[str, dict[str, Any]],
    c_cols: dict[str, dict[str, Any]],
    cand_col_formulas: dict[str, list[tuple[str, int, str]]],
) -> tuple[bool, str | None]:
    """Validate forecast formula -> driver_input transitions (continuation or ratio direction switch).

    Returns ``(is_allowed, custom_error_message_or_none)``.
    """
    if not b_formula:
        return False, None
    cand_u = cand_coord.upper()
    cand_col_u = cand_col_s.upper()
    same_col_users: list[tuple[str, int, str]] = []
    for res_coord, res_row, res_formula in cand_col_formulas.get(cand_col_u, ()):
        if res_row == cand_row_i:
            continue
        if _is_positive_amount_formula_user(res_coord, res_row, res_formula, cand_u, sh_name, c_cells, c_lim):
            same_col_users.append((res_coord, res_row, res_formula))

    lbl = str(row_meta.get("label") or b_row_meta.get("label") or "")
    if _YOY_LABEL_RE.search(lbl) and col_meta.get("kind") == "quarter" and same_col_users:
        cur_yr, cur_q = col_meta.get("year"), col_meta.get("quarter")
        cur_ord = (int(cur_yr) * 4 + int(cur_q)) if (cur_yr and cur_q) else None
        q_cols_sorted = [
            c.upper()
            for c, m in sorted(
                ((k, v) for k, v in c_cols.items() if v.get("kind") == "quarter"),
                key=lambda kv: column_index_from_string(kv[0]),
            )
        ]
        q_pos = {c: idx for idx, c in enumerate(q_cols_sorted)}
        for res_coord, res_row, res_formula in same_col_users:
            # The real base may hide behind a name, a whole column or INDEX/OFFSET; don't guess.
            if _has_unresolved_refs(res_formula, sh_name):
                continue
            res_refs = model_fingerprint.extract_formula_refs(res_formula, sh_name)
            deltas: set[int] = set()
            empty_t4 = False
            other_ref = False
            for rsh, rcoord in res_refs:
                if rsh != sh_name:
                    other_ref = True
                    continue
                rc_col, rc_row = coordinate_from_string(rcoord.upper())
                rc_u = rc_col.upper()
                if rc_u == cand_col_u and rc_row in (res_row, cand_row_i):
                    continue
                if rc_row != res_row:
                    other_ref = True
                    continue
                ref_meta = c_cols.get(rc_u)
                if not ref_meta or ref_meta.get("kind") != "quarter":
                    other_ref = True
                    continue
                ref_yr, ref_q = ref_meta.get("year"), ref_meta.get("quarter")
                if cur_ord is not None and ref_yr and ref_q:
                    delta = cur_ord - (int(ref_yr) * 4 + int(ref_q))
                elif cand_col_u in q_pos and rc_u in q_pos:
                    delta = q_pos[cand_col_u] - q_pos[rc_u]
                else:
                    other_ref = True
                    continue
                if delta == 4:
                    ref_cell = c_cells.get(f"{rc_u}{rc_row}") or {}
                    ref_cat = ref_cell.get("category")
                    if ref_cat not in ("formula", "input") or (
                        ref_cat == "formula" and isinstance(ref_cell.get("cached_value"), str)
                    ):
                        empty_t4 = True
                        continue
                elif delta != 1:
                    other_ref = True
                deltas.add(delta)
            # IF(ISNUMBER(t-4),t-4,t-1) with an empty t-4 base can only grow off t-1; any other base
            # the formula could fall back to (another sheet, another row or column) keeps it unreported.
            if empty_t4 and (deltas != {1} or other_ref):
                continue
            if 1 in deltas and 4 not in deltas:
                return (
                    False,
                    f"YoY row {sh_name}!{cand_u} ({lbl}) holds a QoQ driver input referenced by "
                    f"{res_coord} ({res_formula}); leave YoY blank when prior-year quarter base is "
                    f"missing instead of writing QoQ growth into a YoY row",
                )

    b_is_assumption_styled = (b_cell.get("role_norm") or {}).get("fill_rgb") == model_style.ASSUMP_FILL
    if (is_ratio_row or b_is_assumption_styled) and _is_same_row_continuation_formula(
        b_formula, sh_name, old_col_s, b_row_i
    ):
        return True, None

    b_refs = model_fingerprint.extract_formula_refs(b_formula, sh_name)
    is_cross_row_ratio = ("/" in b_formula) and any(
        coordinate_from_string(rc.upper())[1] != b_row_i for _, rc in b_refs
    )
    if is_cross_row_ratio and same_col_users:
        return True, None

    return False, None


def _detect_scope_changes(
    base_fp: dict[str, Any],
    cand_fp: dict[str, Any],
    coord_map: dict[str, Any],
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    """Compute effective touched_cells, touched_cols, and rollover_actual_cells even if coord_map is sparse."""
    touched_cells: dict[str, set[str]] = defaultdict(set)
    for sh, cs in (coord_map.get("touched_cells") or {}).items():
        for c in cs:
            touched_cells[sh].add(str(c).upper())

    # Diff candidate vs mapped baseline cells so manual/unregistered edits are still caught!
    for sh_name, c_sh in (cand_fp.get("sheets") or {}).items():
        b_sh = (base_fp.get("sheets") or {}).get(sh_name)
        if b_sh is None:
            for coord in (c_sh.get("cells") or {}):
                touched_cells[sh_name].add(coord.upper())
            continue
        b_mapped: dict[str, dict[str, Any]] = {}
        for old_coord, b_cell in (b_sh.get("cells") or {}).items():
            nc = model_edit.map_coord_str(coord_map, sh_name, old_coord)
            if nc:
                b_mapped[nc.upper()] = b_cell
        for coord, c_cell in (c_sh.get("cells") or {}).items():
            cu = coord.upper()
            b_cell = b_mapped.get(cu)
            if b_cell is None:
                touched_cells[sh_name].add(cu)
                continue
            if c_cell.get("category") != b_cell.get("category"):
                touched_cells[sh_name].add(cu)
            elif c_cell.get("category") == "formula":
                if _norm_formula(c_cell.get("formula")) != _norm_formula(b_cell.get("formula")):
                    # Check if change is pure structural shift
                    ops = coord_map.get("ops") or []
                    if ops:
                        all_sh = [s["name"] for s in (base_fp.get("sheet_order") or [])]
                        exp_f = _replay_formula_through_ops(b_cell.get("formula") or "", sh_name, all_sh, ops)
                        if _norm_formula(c_cell.get("formula")) != _norm_formula(exp_f):
                            touched_cells[sh_name].add(cu)
                    else:
                        touched_cells[sh_name].add(cu)
            elif not _num_close(c_cell.get("cached_value"), b_cell.get("cached_value")):
                touched_cells[sh_name].add(cu)

    touched_cols: dict[str, set[str]] = defaultdict(set)
    for sh, cs in touched_cells.items():
        for coord in cs:
            col_s, _ = coordinate_from_string(coord)
            touched_cols[sh].add(col_s.upper())
    for sh, cols in (coord_map.get("added_period_cols") or {}).items():
        for col_s in cols:
            touched_cols[sh].add(str(col_s).upper())
    for sh, cols in (coord_map.get("rollover_actual_cols") or {}).items():
        for col_s in cols:
            touched_cols[sh].add(str(col_s).upper())

    rollover_cells: dict[str, set[str]] = defaultdict(set)
    for sh, cs in (coord_map.get("rollover_actual_cells") or {}).items():
        for c in cs:
            rollover_cells[sh].add(str(c).upper())

    return touched_cells, touched_cols, rollover_cells


_FC_BUILD_REQUIRED_SHEETS: tuple[str, ...] = (
    "Cover",
    "Facts",
    "Revenue Model",
    "Income Statement",
    "Cash Flow Statement",
    "Balance Sheet",
    "Scenarios",
    "Guidance vs Actual",
    "Street vs House",
    "DCF Inputs",
    "DCF",
    "Sensitivity Analysis",
    "Comparable Companies",
    "Valuation Summary",
    "Checks",
)
_FC_UPDATE_REQUIRED_SHEETS: tuple[str, ...] = (
    "Facts",
    "Guidance vs Actual",
    "Street vs House",
    "Checks",
)


def _missing_full_coverage_sheets(sheet_names: list[str], mode: str) -> list[str]:
    """Return required full-coverage sheets missing from ``sheet_names`` per ``model-spec.md``."""
    lowered = {s.strip().lower() for s in sheet_names}
    missing: list[str] = []
    if str(mode).strip().lower() == "build":
        if model_fingerprint.find_changelog_sheet(sheet_names) is None:
            missing.append("README & Changelog")
        required = _FC_BUILD_REQUIRED_SHEETS
    else:
        required = _FC_UPDATE_REQUIRED_SHEETS
    for req in required:
        if req.lower() not in lowered:
            missing.append(req)
    return missing


def _read_workbook_sheet_names(xlsx_path: Path) -> tuple[bool, list[str], str]:
    """Read worksheet names directly from an ``.xlsx`` file on disk (read-only)."""
    ok_read, read_msg = model_readable.check_workbook_readable(xlsx_path)
    if not ok_read:
        return False, [], read_msg
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        with zipfile.ZipFile(xlsx_path, "r") as zf:
            wb_xml = zf.read("xl/workbook.xml")
        root = etree.fromstring(wb_xml, parser=parser)
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        names = [
            str(el.get("name") or "")
            for el in root.iter(f"{{{ns}}}sheet")
            if el.get("name")
        ]
        if not names:
            return False, [], "workbook.xml contains no worksheet entries"
        return True, names, ""
    except Exception as exc:
        return False, [], str(exc)


def check_required_sheets(
    *,
    candidate_path: str | Path,
    workflow: str = "full-coverage",
    mode: str = "update",
) -> dict[str, Any]:
    """Independently inspect candidate workbook sheets on disk and classify as
    ``complete``, ``missing``, or ``unverified``."""
    cand = Path(candidate_path).expanduser().resolve()
    eff_mode = str(mode or "update").strip().lower()
    if eff_mode not in ("build", "update"):
        eff_mode = "update"
    ok_sh, sheet_names, err = _read_workbook_sheet_names(cand)
    if not ok_sh:
        return {
            "ok": False,
            "status": "unverified",
            "readable": False,
            "candidate_path": str(cand),
            "workflow": str(workflow or "").strip(),
            "mode": eff_mode,
            "sheet_names": [],
            "missing_required_sheets": [],
            "summary": f"{cand.name}: unverified ({err or 'unreadable workbook'})",
            "error": err,
        }
    missing = (
        _missing_full_coverage_sheets(sheet_names, eff_mode)
        if str(workflow or "").strip() == "full-coverage"
        else []
    )
    summary = (
        f"{cand.name}: missing {len(missing)} required sheet(s) ({', '.join(missing)})"
        if missing
        else f"{cand.name}: complete ({len(sheet_names)} sheets, mode={eff_mode})"
    )
    return {
        "ok": len(missing) == 0,
        "status": "missing" if missing else "complete",
        "readable": True,
        "candidate_path": str(cand),
        "workflow": str(workflow or "").strip(),
        "mode": eff_mode,
        "sheet_names": sheet_names,
        "missing_required_sheets": missing,
        "summary": summary,
        "error": None,
    }


def _empty_baseline_fp() -> dict[str, Any]:
    return {
        "source_path": None,
        "source_sha256": None,
        "sheet_order": [],
        "sheets": {},
        "defined_names": [],
        "tables": {},
        "external_links_baseline": {"cells": []},
        "circular_baseline": [],
        "calc_properties": {"full_calc_on_load": False},
    }


def _gc_zero_oracle_check(gc_info: dict[str, Any] | None) -> bool:
    if not isinstance(gc_info, dict) or not gc_info.get("opened"):
        return False
    checked = gc_info.get("checked")
    if not (isinstance(checked, int) and not isinstance(checked, bool) and checked == 0):
        return False
    fc = _opt_int(gc_info.get("formula_cells"))
    no = _opt_int(gc_info.get("no_oracle"))
    return (fc is not None and fc > 0) or (no is not None and no > 0)


_MODEL_SHEET_TAG_RE = re.compile(r"^model\s*[-–—_:\s]\s*([A-Za-z0-9._-]+)$", re.IGNORECASE)


def _baseline_other_company_model_tags(base_fp: dict[str, Any], target_ticker: str) -> set[str]:
    """Return company tags that own a distinct ``Model - <tag>`` sheet in the baseline."""
    tk_u = target_ticker.strip().upper()
    tags: set[str] = set()
    for entry in base_fp.get("sheet_order") or []:
        sh_name = str(entry.get("name") or "").strip()
        raw_tag = entry.get("company_tag")
        tag_u = str(raw_tag).strip().upper() if raw_tag is not None and str(raw_tag).strip() else ""
        if not sh_name.lower().startswith("model"):
            continue
        m_mod = _MODEL_SHEET_TAG_RE.match(sh_name)
        if m_mod:
            cand_tag = m_mod.group(1).strip().upper()
            if cand_tag and cand_tag != tk_u:
                tags.add(cand_tag)
            continue
        if tag_u and tag_u != tk_u:
            tags.add(tag_u)
    return tags


def _classify_extract_dropped_sheets(
    base_fp: dict[str, Any],
    missing_sheets: list[str],
    ticker: str,
) -> tuple[list[str], list[str]]:
    """Split ``missing_sheets`` into ``(dropped_non_target, dropped_unexpected)``.

    A dropped sheet counts as a non-target company sheet ONLY when its ``company_tag``
    belongs to another company that owns a ``Model - <tag>`` sheet in the baseline (and
    differs from ``ticker``). Shared sheets, period-tagged sheets (e.g. ``Comps - FY26``),
    and target-company sheets stay in ``dropped_unexpected`` so C01 reports them.
    """
    tk_u = ticker.strip().upper()
    peer_model_tags = _baseline_other_company_model_tags(base_fp, tk_u)
    tag_by_sheet: dict[str, str | None] = {
        str(entry["name"]): (
            str(entry["company_tag"]).strip().upper()
            if entry.get("company_tag") is not None and str(entry.get("company_tag")).strip()
            else None
        )
        for entry in (base_fp.get("sheet_order") or [])
        if entry.get("name")
    }
    dropped_non_target: list[str] = []
    dropped_unexpected: list[str] = []
    for sh in missing_sheets:
        tag_u = tag_by_sheet.get(sh)
        if tag_u and tag_u != tk_u and tag_u in peer_model_tags:
            dropped_non_target.append(sh)
        else:
            dropped_unexpected.append(sh)
    return dropped_non_target, dropped_unexpected


def run_checks(
    *,
    candidate_path: str | Path,
    ticker: str,
    baseline_path: str | Path | None = None,
    fingerprint: dict[str, Any] | None = None,
    coord_map: dict[str, Any] | None = None,
    consensus_diff: dict[str, Any] | None = None,
    mode: str = "update",
    failed_stages: list[str] | None = None,
    workflow: str = "company-model",
    extract_single: bool = False,
) -> dict[str, Any]:
    """Execute deterministic C01-C14 checks and return structured 4-class findings."""
    cand = Path(candidate_path).expanduser().resolve()
    tk = ticker.strip().upper()
    findings: list[dict[str, Any]] = []
    optional_notices: list[str] = []

    # C01.1 Readability
    ok_read, read_msg = model_readable.check_workbook_readable(cand)
    if not ok_read:
        _add_finding(findings, "C01", "actionable", f"Candidate workbook unreadable: {read_msg}")
        return {
            "candidate_path": str(cand),
            "candidate_sha256": model_fingerprint.file_sha256(cand) if cand.is_file() else None,
            "readable": False,
            "findings": findings,
            "optional_notices": optional_notices,
            "dynamic_refs": [],
            "missing_required_sheets": [],
            "counts": {"actionable": 1, "baseline_legacy": 0, "missing_evidence": 0, "not_applicable": 0},
        }

    cand_fp = model_fingerprint.build_fingerprint(cand, ticker=tk)
    cand_sha = cand_fp["source_sha256"]
    cand_sha_l = str(cand_sha or "").strip().lower()

    raw_base_fp: dict[str, Any] | None = None
    eff_baseline_path: str | Path | None = baseline_path
    same_file_baseline = False
    if fingerprint is not None:
        fp_sha_l = str(fingerprint.get("source_sha256") or "").strip().lower()
        if fp_sha_l and fp_sha_l == cand_sha_l:
            bp_resolved = Path(baseline_path).expanduser().resolve() if baseline_path is not None else None
            if bp_resolved is not None and bp_resolved.is_file():
                bp_sha_l = model_fingerprint.file_sha256(bp_resolved).strip().lower()
                if bp_sha_l != cand_sha_l:
                    raw_base_fp = model_fingerprint.build_fingerprint(bp_resolved, ticker=tk)
                    optional_notices.append(
                        "传入的基线指纹与候选文件哈希相同，已改用 --baseline 指定的起点文件作为基线"
                    )
                else:
                    same_file_baseline = True
            else:
                same_file_baseline = True
        else:
            raw_base_fp = fingerprint
    elif baseline_path is not None:
        bp_resolved = Path(baseline_path).expanduser().resolve()
        built_base = model_fingerprint.build_fingerprint(bp_resolved, ticker=tk)
        if str(built_base.get("source_sha256") or "").strip().lower() == cand_sha_l:
            same_file_baseline = True
        else:
            raw_base_fp = built_base

    if raw_base_fp is not None:
        has_distinct_baseline = True
        base_fp = raw_base_fp
        base_sha: str | None = base_fp.get("source_sha256")
    else:
        has_distinct_baseline = False
        eff_baseline_path = None
        base_fp = _empty_baseline_fp()
        base_sha = None
        if same_file_baseline:
            optional_notices.append(
                "基线与候选文件哈希相同（同一文件），已按无基线处理，问题按新问题归类"
            )

    cm = dict(coord_map or {})
    cm.setdefault("ops", [])
    cm.setdefault("touched_cells", {})
    cm.setdefault("added_period_cols", {})
    cm.setdefault("rollover_actual_cols", {})
    cm.setdefault("rollover_actual_cells", {})
    cm.setdefault("recast_actual_cells", {})
    cm.setdefault("consensus_snapshot_cells", {})

    is_unchanged = False
    touched_cells, touched_cols, rollover_cells = _detect_scope_changes(base_fp, cand_fp, cm)
    target_sheets = _target_sheets_for_ticker(cand_fp, tk)
    non_target_sheets = _non_target_company_sheets(base_fp, tk)

    # C01.2 Sheet order & C01.3 Changelog
    base_order = [s["name"] for s in (base_fp.get("sheet_order") or [])]
    cand_order = [s["name"] for s in (cand_fp.get("sheet_order") or [])]
    missing_sheets = [s for s in base_order if s not in cand_order]
    retained_base_sheets = [s for s in base_order if s in cand_order]
    is_single_company_extract = bool(has_distinct_baseline and extract_single)
    dropped_non_target_sheets: list[str] = []
    dropped_unexpected_sheets: list[str] = []
    if is_single_company_extract and missing_sheets:
        dropped_non_target_sheets, dropped_unexpected_sheets = _classify_extract_dropped_sheets(
            base_fp, missing_sheets, tk
        )

    if is_single_company_extract:
        has_target_model_sheet = any(
            str(entry.get("name") or "").strip().lower().startswith("model")
            and (entry.get("company_tag") is None or str(entry.get("company_tag")).strip().upper() == tk)
            for entry in (cand_fp.get("sheet_order") or [])
        )
        if not has_target_model_sheet:
            _add_finding(
                findings,
                "C01",
                "actionable",
                f"Candidate missing target company model sheet for {tk} in single-company extract",
            )

    if missing_sheets:
        if is_single_company_extract:
            if dropped_unexpected_sheets:
                _add_finding(
                    findings,
                    "C01",
                    "actionable",
                    f"Missing target or shared baseline sheets in single-company extract ({tk}): {', '.join(dropped_unexpected_sheets)}",
                )
            common_in_cand = [s for s in cand_order if s in base_order]
            if common_in_cand != retained_base_sheets:
                _add_finding(
                    findings,
                    "C01",
                    "actionable",
                    f"Retained sheet relative order changed: expected {retained_base_sheets}, got {common_in_cand}",
                )
        else:
            _add_finding(findings, "C01", "actionable", f"Missing baseline sheets: {', '.join(missing_sheets)}")
    else:
        common_in_cand = [s for s in cand_order if s in base_order]
        if common_in_cand != base_order:
            _add_finding(
                findings,
                "C01",
                "actionable",
                f"Sheet relative order changed: expected {base_order}, got {common_in_cand}",
            )

    missing_required_sheets: list[str] = []
    if str(workflow or "").strip() == "full-coverage":
        missing_required_sheets = _missing_full_coverage_sheets(cand_order, mode)
        if missing_required_sheets:
            _add_finding(
                findings,
                "C01",
                "actionable",
                f"full-coverage ({mode}) missing required worksheets per model-spec.md: {', '.join(missing_required_sheets)}",
            )

    if not is_unchanged:
        rm_sh = model_fingerprint.find_changelog_sheet(cand_order)
        if rm_sh is None:
            _add_finding(findings, "C01", "actionable", "Missing README & Changelog / Change Log worksheet")
        else:
            base_rm_cells = (base_fp.get("sheets") or {}).get(rm_sh, {}).get("cells") or {}
            cand_rm_cells = (cand_fp.get("sheets") or {}).get(rm_sh, {}).get("cells") or {}
            base_max_r = max((coordinate_from_string(c)[1] for c in base_rm_cells), default=0)
            cand_max_r = max((coordinate_from_string(c)[1] for c in cand_rm_cells), default=0)
            if cand_max_r <= base_max_r:
                _add_finding(
                    findings,
                    "C01",
                    "actionable",
                    f"No new changelog row appended in {rm_sh!r} for this update",
                    sheet=rm_sh,
                )

    # C02 Period coverage, historical actual preservation & forecast sequence continuity
    for sh_name in target_sheets:
        b_sh = (base_fp.get("sheets") or {}).get(sh_name)
        c_sh = (cand_fp.get("sheets") or {}).get(sh_name)
        if not c_sh:
            continue
        c_axis = c_sh.get("period_axis") or {}
        c_cols = c_axis.get("columns") or {}
        c_hdr_r = c_axis.get("header_row") or 1
        period_headers_changed = False

        if b_sh:
            b_axis = b_sh.get("period_axis") or {}
            b_cols = b_axis.get("columns") or {}
            b_hdr_r = b_axis.get("header_row") or 1
            cand_actual_periods = {
                str(m.get("normalized") or m.get("raw") or "").upper()
                for m in c_cols.values()
                if m.get("kind") in ("annual", "quarter") and not m.get("is_forecast")
            }
            for col_l, meta in b_cols.items():
                if meta.get("kind") not in ("annual", "quarter"):
                    continue
                old_ci = int(meta.get("col_index") or column_index_from_string(col_l))
                mapped_pos = model_edit.map_coord(cm, sh_name, b_hdr_r, old_ci)
                mapped_col_l = get_column_letter(mapped_pos[1]) if mapped_pos is not None else None
                mapped_c_meta = c_cols.get(mapped_col_l) if mapped_col_l else None
                if not meta.get("is_forecast"):
                    norm_p = str(meta.get("normalized") or meta.get("raw") or "").upper()
                    if mapped_c_meta and mapped_c_meta.get("is_forecast"):
                        _add_finding(
                            findings,
                            "C02",
                            "actionable",
                            f"Historical actual period {meta.get('raw')!r} ({col_l}->{mapped_col_l}) was changed to forecast {mapped_c_meta.get('raw')!r}",
                            sheet=sh_name,
                            cell=f"{mapped_col_l}{c_hdr_r}",
                        )
                    elif norm_p and norm_p not in cand_actual_periods:
                        _add_finding(
                            findings,
                            "C02",
                            "actionable",
                            f"Historical period column {meta.get('raw')!r} ({col_l}) was removed or lost actual status",
                            sheet=sh_name,
                            cell=f"{mapped_col_l or col_l}{c_hdr_r}",
                        )
                if mapped_c_meta is None or str(mapped_c_meta.get("raw") or "") != str(meta.get("raw") or ""):
                    period_headers_changed = True
            if len(c_cols) != len(b_cols):
                period_headers_changed = True

        # Non-Dec FY label check
        if c_axis.get("fiscal_year_end_month", 12) != 12 and not c_axis.get("fiscal_year_end_explicit"):
            b_non_dec_unlabeled = bool(
                b_sh
                and (b_sh.get("period_axis") or {}).get("fiscal_year_end_month", 12) != 12
                and not (b_sh.get("period_axis") or {}).get("fiscal_year_end_explicit")
            )
            sev = "baseline_legacy" if (b_non_dec_unlabeled and mode != "build") else "actionable"
            _add_finding(
                findings,
                "C02",
                sev,
                f"Non-December fiscal year (ends month {c_axis.get('fiscal_year_end_month')}) not explicitly noted in header/A2",
                sheet=sh_name,
            )

        # Forecast span & continuity check (compare vs baseline so untouched legacy gaps stay baseline_legacy)
        if sh_name.lower().startswith("model") and (
            mode == "build" or cm["added_period_cols"].get(sh_name) or period_headers_changed
        ):
            c_fy_mo = int(c_axis.get("fiscal_year_end_month") or 12)
            b_axis_seq = (b_sh.get("period_axis") or {}) if b_sh else {}
            b_fy_mo = int(b_axis_seq.get("fiscal_year_end_month") or c_fy_mo)
            c_seq = _check_period_sequence(c_cols, fy_end_month=c_fy_mo)
            b_seq = _check_period_sequence(b_axis_seq.get("columns") or {}, fy_end_month=b_fy_mo)

            if c_seq["ann_span_short"]:
                b_same_ann = bool(
                    b_sh
                    and b_seq["ann_span_short"]
                    and b_seq["missing_fc_ann"] == c_seq["missing_fc_ann"]
                    and mode != "build"
                )
                sev = "baseline_legacy" if b_same_ann else "actionable"
                _add_finding(
                    findings, "C02", sev,
                    f"Annual forecast span incomplete ({c_seq['fc_ann_years']}; missing {c_seq['missing_fc_ann']}); require 3 full forecast years {c_seq['expected_fc_ann']}",
                    sheet=sh_name,
                )
            if c_seq["non_consec_ann"]:
                sev = "baseline_legacy" if (b_sh and b_seq["non_consec_ann"] == c_seq["non_consec_ann"] and mode != "build") else "actionable"
                _add_finding(
                    findings, "C02", sev,
                    f"Non-consecutive annual forecast years detected: {c_seq['fc_ann_years']}",
                    sheet=sh_name,
                )
            if c_seq["zero_fc_q"]:
                sev = "baseline_legacy" if (b_sh and b_seq["zero_fc_q"] and mode != "build") else "actionable"
                _add_finding(
                    findings, "C02", sev,
                    "Model sheet has quarterly columns but zero forecast quarters",
                    sheet=sh_name,
                )
            elif c_seq["missing_fc_q"]:
                b_miss_set = set(b_seq["missing_fc_q"]) if b_sh else set()
                new_missing_q = [q for q in c_seq["missing_fc_q"] if q not in b_miss_set]
                sev = "baseline_legacy" if (b_sh and not new_missing_q and mode != "build") else "actionable"
                miss_fmt = [f"{q}Q{y % 100:02d}E" for y, q in (new_missing_q or c_seq["missing_fc_q"])]
                _add_finding(
                    findings, "C02", sev,
                    f"Missing required forecast quarter(s) after latest actual quarter: {miss_fmt}",
                    sheet=sh_name,
                )
            if c_seq["skipped_q"]:
                sev = "baseline_legacy" if (b_sh and b_seq["skipped_q"] == c_seq["skipped_q"] and mode != "build") else "actionable"
                _add_finding(
                    findings, "C02", sev,
                    f"Skipped quarter(s) in quarterly forecast sequence: {c_seq['skipped_q']}",
                    sheet=sh_name,
                )

    # C03 Round-scoped formula protection & rollover actual auto-exemption
    for sh_name in target_sheets:
        if any(k in sh_name.lower() for k in ("readme", "changelog", "consensus")):
            continue
        c_sh = (cand_fp.get("sheets") or {}).get(sh_name)
        b_sh = (base_fp.get("sheets") or {}).get(sh_name)
        if not c_sh:
            continue
        c_axis = c_sh.get("period_axis") or {}
        c_cols = c_axis.get("columns") or {}
        hdr_r = c_axis.get("header_row") or 1
        c_cells = c_sh.get("cells") or {}
        c_lim = c_sh.get("line_item_map") or {}
        b_cells = (b_sh.get("cells") or {}) if b_sh else {}
        b_lim = (b_sh.get("line_item_map") or {}) if b_sh else {}

        # Map baseline cells -> candidate coords
        b_mapped_cells: dict[str, tuple[str, dict[str, Any]]] = {}
        for old_coord, b_cell in b_cells.items():
            nc = model_edit.map_coord_str(cm, sh_name, old_coord)
            if nc:
                b_mapped_cells[nc.upper()] = (old_coord.upper(), b_cell)

        roll_cols = {c.upper() for c in (cm["rollover_actual_cols"].get(sh_name) or ())}
        added_cols = {c.upper() for c in (cm["added_period_cols"].get(sh_name) or ())}
        sh_touched = touched_cells.get(sh_name, set())
        sh_roll_cells = rollover_cells.get(sh_name, set())
        sh_recast_cells = {str(c).upper() for c in (cm.get("recast_actual_cells") or {}).get(sh_name, ())}
        cand_col_formulas: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
        for fc_coord, fc_cell in c_cells.items():
            if fc_cell.get("category") == "formula" and fc_cell.get("formula"):
                f_col, f_row = coordinate_from_string(fc_coord.upper())
                cand_col_formulas[f_col.upper()].append((fc_coord.upper(), f_row, str(fc_cell["formula"])))

        for coord, c_cell in c_cells.items():
            cu = coord.upper()
            col_s, row_i = coordinate_from_string(cu)
            if row_i <= hdr_r:
                continue
            col_meta = c_cols.get(col_s)
            if not col_meta or col_meta.get("kind") not in ("annual", "quarter"):
                continue

            in_scope = (cu in sh_touched) or (col_s in roll_cols) or (col_s in added_cols)
            b_pair = b_mapped_cells.get(cu)
            b_cell = b_pair[1] if b_pair else None
            b_col_s, b_row_i = coordinate_from_string(b_pair[0]) if b_pair else (col_s, row_i)
            row_meta = c_lim.get(str(row_i)) or b_lim.get(str(b_row_i)) or {}
            b_row_meta = b_lim.get(str(b_row_i)) or {}
            is_sub_or_ratio = bool(
                row_meta.get("is_subtotal_or_ratio")
                or (b_cell and b_cell.get("is_subtotal_or_ratio_row"))
                or c_cell.get("is_subtotal_or_ratio_row")
            )

            # Case 1: Baseline was formula, candidate is now non-formula constant
            if b_cell is not None and b_cell.get("category") == "formula" and c_cell.get("category") != "formula":
                if not in_scope:
                    _add_finding(
                        findings, "C03", "baseline_legacy",
                        f"Untouched cell {sh_name}!{cu} is constant",
                        sheet=sh_name, cell=cu,
                    )
                    continue
                col_kind = str(col_meta.get("kind") or "")
                is_ratio_row = _is_ratio_row_or_cell(row_meta, c_cell, b_cell, b_row_meta=b_row_meta)
                if not col_meta.get("is_forecast"):
                    is_roll_col = col_s in roll_cols
                    usable_sum = _has_usable_same_col_sum_structure(
                        b_cell.get("formula"),
                        sh_name,
                        b_col_s,
                        b_row_i,
                        col_s,
                        row_i,
                        cu,
                        cm,
                        c_cells,
                        c_cols,
                        col_kind,
                    )
                    if c_cell.get("category") == "input" and not is_ratio_row and not usable_sum:
                        if is_roll_col:
                            if (
                                _baseline_has_peer_hist_actual_inputs(b_sh, b_row_i, col_kind)
                                or _same_col_deps_missing_or_reversed(
                                    b_cell.get("formula"),
                                    sh_name,
                                    b_col_s,
                                    b_row_i,
                                    col_s,
                                    row_i,
                                    cu,
                                    cm,
                                    c_cells,
                                )
                                or (cu in sh_roll_cells)
                                or (not is_sub_or_ratio)
                            ):
                                continue
                        elif cu in sh_recast_cells:
                            if (
                                _baseline_has_peer_hist_actual_inputs(b_sh, b_row_i, col_kind)
                                or _same_col_deps_missing_or_reversed(
                                    b_cell.get("formula"),
                                    sh_name,
                                    b_col_s,
                                    b_row_i,
                                    col_s,
                                    row_i,
                                    cu,
                                    cm,
                                    c_cells,
                                )
                            ):
                                continue
                    if is_roll_col:
                        _add_finding(
                            findings, "C03", "actionable",
                            f"Subtotal/total/ratio row converted to constant in rollover column {col_s}: {sh_name}!{cu}",
                            sheet=sh_name, cell=cu,
                        )
                    else:
                        _add_finding(
                            findings, "C03", "actionable",
                            f"Formula degraded to constant: {sh_name}!{cu} (was {b_cell.get('formula')})",
                            sheet=sh_name, cell=cu,
                        )
                    continue

                if col_meta.get("is_forecast") and c_cell.get("category") == "input" and c_cell.get("subcategory") == "driver_input":
                    allowed_drv, drv_err = _check_forecast_driver_input_transition(
                        b_cell.get("formula"),
                        sh_name,
                        b_col_s,
                        b_row_i,
                        col_s,
                        row_i,
                        cu,
                        col_meta,
                        row_meta,
                        b_row_meta,
                        b_cell,
                        is_ratio_row,
                        c_cells,
                        c_lim,
                        c_cols,
                        cand_col_formulas,
                    )
                    if allowed_drv:
                        continue
                    if drv_err:
                        _add_finding(
                            findings, "C03", "actionable",
                            drv_err,
                            sheet=sh_name, cell=cu,
                        )
                        continue

                # Plugin formula extracted to input+ref is checked by whether formula remains;
                # here cell itself lost its formula outside rollover/recast/driver transition -> actionable!
                _add_finding(
                    findings, "C03", "actionable",
                    f"Formula degraded to constant: {sh_name}!{cu} (was {b_cell.get('formula')})",
                    sheet=sh_name, cell=cu,
                )
                continue

            # Case 2: Forecast column constant on a newly added/touched cell
            if col_meta.get("is_forecast") and c_cell.get("category") == "input":
                subcat = c_cell.get("subcategory")
                if subcat in ("driver_input", "guidance_input", "consensus_snapshot"):
                    continue
                if not in_scope:
                    _add_finding(
                        findings, "C03", "baseline_legacy",
                        f"Untouched baseline forecast constant at {sh_name}!{cu}",
                        sheet=sh_name, cell=cu,
                    )
                elif is_sub_or_ratio or row_meta.get("row_type") in ("flow", "eps", "ratio"):
                    # Check if this row normally uses formulas in peer forecast cols
                    has_peer_formula = any(
                        c_cells.get(f"{oc}{row_i}", {}).get("category") == "formula"
                        for oc, om in c_cols.items()
                        if oc != col_s and om.get("kind") == col_meta.get("kind") and om.get("is_forecast")
                    )
                    if is_sub_or_ratio or has_peer_formula:
                        _add_finding(
                            findings, "C03", "actionable",
                            f"Forecast amount/subtotal/ratio cell written as hard-coded constant: {sh_name}!{cu}",
                            sheet=sh_name, cell=cu,
                        )
                    else:
                        _add_finding(
                            findings, "C03", "not_applicable",
                            f"Unclassified forecast input at {sh_name}!{cu}",
                            sheet=sh_name, cell=cu,
                        )
                else:
                    _add_finding(
                        findings, "C03", "not_applicable",
                        f"Unclassified input at {sh_name}!{cu}",
                        sheet=sh_name, cell=cu,
                    )

    # C04 Consensus snapshot isolation & diff rationale
    dep_graph, rect_graph, dynamic_cells = _build_full_dependency_graph(cand_fp)
    base_dep_graph, base_rect_graph, _ = _build_full_dependency_graph(base_fp)
    snapshot_nodes, snapshot_entries = _extract_snapshot_entries(cand_fp, cm)
    snap_target_idx = _index_target_coords(snapshot_nodes)
    comparison_nodes = _collect_consensus_comparison_nodes(
        cand_fp,
        target_sheets,
        snapshot_nodes,
        dep_graph,
        rect_graph,
        snap_target_idx,
    )

    base_snapshot_nodes: set[tuple[str, str]] = set()
    for bsh_name, bsh_data in (base_fp.get("sheets") or {}).items():
        for sc in (bsh_data.get("semantic_anchors") or {}).get("consensus_snapshot_cells") or ():
            base_snapshot_nodes.add((bsh_name, sc.upper()))
    base_snap_idx = _index_target_coords(base_snapshot_nodes)

    # Check snapshot metadata (source & as-of date) on touched snapshot cells
    for entry in snapshot_entries:
        s_sh, s_crd = entry["node"]
        if not entry.get("has_src_date"):
            in_scope_s = s_crd in touched_cells.get(s_sh, set())
            _add_finding(
                findings, "C04", "actionable" if in_scope_s else "baseline_legacy",
                f"Consensus snapshot cell {s_sh}!{s_crd} is missing source_type or as_of_date",
                sheet=s_sh, cell=s_crd,
            )

    # Check House forecast/result cells across non-meta sheets (including consensus-named sheets;
    # snapshot cells and comparison outputs such as Diff / Diff % are exempted by role above)
    for sh_name in target_sheets:
        if _is_meta_sheet(sh_name):
            continue
        is_consensus_sh = model_fingerprint._is_consensus_sheet_name(sh_name)
        sh_data = (cand_fp.get("sheets") or {}).get(sh_name)
        b_sh = (base_fp.get("sheets") or {}).get(sh_name)
        if not sh_data:
            continue
        cols = (sh_data.get("period_axis") or {}).get("columns") or {}
        hdr_r = (sh_data.get("period_axis") or {}).get("header_row") or 1
        anchors = sh_data.get("semantic_anchors") or {}
        lim = sh_data.get("line_item_map") or {}
        result_rows = {
            r for r in (
                anchors.get("total_revenue_row"),
                anchors.get("gross_profit_row"),
                anchors.get("operating_income_row"),
                anchors.get("net_income_row"),
                anchors.get("eps_row"),
            )
            if r is not None
        }
        sh_touched = touched_cells.get(sh_name, set())
        b_mapped_c04: dict[str, tuple[str, dict[str, Any]]] = {}
        if b_sh:
            for old_c, bc in (b_sh.get("cells") or {}).items():
                nc = model_edit.map_coord_str(cm, sh_name, old_c)
                if nc:
                    b_mapped_c04[nc.upper()] = (old_c.upper(), bc)

        for coord, c_cell in (sh_data.get("cells") or {}).items():
            cu = coord.upper()
            node = (sh_name, cu)
            # Consensus snapshot cells have the external-reference-input role, never House forecast/result
            if node in snapshot_nodes or c_cell.get("subcategory") == "consensus_snapshot":
                continue
            col_s, row_i = coordinate_from_string(cu)
            if not is_consensus_sh and row_i <= hdr_r:
                continue
            col_meta = cols.get(col_s)
            is_fc = bool(col_meta and col_meta.get("is_forecast"))
            is_touched = cu in sh_touched
            if not is_fc and not is_touched:
                continue

            b_pair = b_mapped_c04.get(cu)
            b_old_coord, b_cell = (b_pair[0], b_pair[1]) if b_pair else (None, None)

            if c_cell.get("category") == "formula":
                if node in comparison_nodes:
                    continue
                hit = _reaches_any(node, snapshot_nodes, dep_graph, rect_graph, snap_target_idx)
                if hit is not None:
                    # Only cells modified in this round can trigger actionable; untouched baseline formulas stay baseline_legacy.
                    if not is_touched:
                        was_legacy_dep = bool(
                            b_old_coord is not None
                            and b_cell is not None
                            and b_cell.get("category") == "formula"
                            and _reaches_any(
                                (sh_name, b_old_coord), base_snapshot_nodes, base_dep_graph, base_rect_graph, base_snap_idx
                            ) is not None
                        )
                        if was_legacy_dep:
                            _add_finding(
                                findings, "C04", "baseline_legacy",
                                f"House forecast/driver formula {sh_name}!{cu} depends on consensus snapshot cell {hit[0]}!{hit[1]} (baseline legacy)",
                                sheet=sh_name, cell=cu,
                                details={"snapshot_ref": f"{hit[0]}!{hit[1]}", "formula": c_cell.get("formula")},
                            )
                        continue
                    _add_finding(
                        findings, "C04", "actionable",
                        f"House forecast/driver formula {sh_name}!{cu} depends on consensus snapshot cell {hit[0]}!{hit[1]} (directly, via range/table, or via defined_names)",
                        sheet=sh_name, cell=cu,
                        details={"snapshot_ref": f"{hit[0]}!{hit[1]}", "formula": c_cell.get("formula")},
                    )
            elif c_cell.get("category") == "input" and (row_i in result_rows or c_cell.get("is_subtotal_or_ratio_row")):
                cv = c_cell.get("cached_value")
                if isinstance(cv, (int, float)) and not isinstance(cv, bool):
                    cell_period = str((col_meta or {}).get("normalized") or (col_meta or {}).get("raw") or "").upper()
                    row_lbl = str((lim.get(str(row_i)) or {}).get("label") or "")
                    cell_mkey = model_consensus._normalize_metric_key(row_lbl) if row_lbl else None
                    # Untouched baseline constants MUST NOT trigger actionable C04!
                    if not is_touched:
                        continue
                    for entry in snapshot_entries:
                        snap_node = entry["node"]
                        snap_val = entry["value"]
                        if not _num_close(cv, snap_val, rel_tol=1e-6, abs_tol=1e-6):
                            continue
                        # Match by (period, metric_key) when snapshot carries period/metric metadata
                        sp = entry.get("period_norm")
                        sm = entry.get("metric_key")
                        if sp and cell_period and sp != cell_period:
                            continue
                        if sm and cell_mkey and sm != cell_mkey:
                            continue
                        _add_finding(
                            findings, "C04", "actionable",
                            f"House result cell {sh_name}!{cu} is a hard-coded constant ({cv}) equal to consensus snapshot {snap_node[0]}!{snap_node[1]}",
                            sheet=sh_name, cell=cu,
                            details={"snapshot_ref": f"{snap_node[0]}!{snap_node[1]}", "value": cv},
                        )
                        break

    # Dynamic refs recorded as review notes (not actionable in P0; handed to P1 review pack)
    dynamic_ref_list: list[dict[str, str]] = []
    for (dsh, dcoord), df in sorted(dynamic_cells.items()):
        if dsh in target_sheets:
            dynamic_ref_list.append({"sheet": dsh, "cell": dcoord, "formula": df})

    # Consensus diff rationale & source check (Prompt R3 #4: hash mismatch -> stage failure ONLY, never actionable!
    # Codex R3 #5 / R4 #3: unaligned basis/currency/unit_scale -> missing_evidence, NEVER actionable!
    # R5 #3: ONLY round-edited / round-affected House cells trigger C04 actionable; untouched baseline content stays baseline_legacy!)
    if consensus_diff is not None:
        if str(consensus_diff.get("model_sha256") or "").lower() != str(cand_sha or "").lower():
            optional_notices.append(
                f"Stale consensus-diff.json hash ({consensus_diff.get('model_sha256')}) != candidate ({cand_sha}); recorded as stage failure only"
            )
        else:
            b_align = consensus_diff.get("basis_alignment") or {}
            b_warns = list(b_align.get("warnings") or [])
            unaligned_n = int(consensus_diff.get("unaligned_count") or b_align.get("unaligned_count") or 0)
            if consensus_diff.get("status") == "missing_evidence" or b_align.get("aligned") is False or unaligned_n > 0:
                reason_txt = "; ".join(b_warns) if b_warns else "No aligned consensus data available for diff comparison"
                _add_finding(
                    findings,
                    "C04",
                    "missing_evidence",
                    f"Consensus comparison missing evidence / unaligned basis: {reason_txt}",
                )
            round_touched_c04: set[tuple[str, str]] = {
                (sh, crd.upper())
                for sh, crds in touched_cells.items()
                if not any(k in sh.lower() for k in ("consensus", "readme", "changelog"))
                for crd in crds
            }
            for sh_tf, crds_tf in (cm.get("touched_formula_cells") or {}).items():
                if not any(k in str(sh_tf).lower() for k in ("consensus", "readme", "changelog")):
                    for crd_tf in (crds_tf or ()):
                        round_touched_c04.add((str(sh_tf), str(crd_tf).upper()))
            round_touched_c04_idx = _index_target_coords(round_touched_c04)
            added_cols_c04: dict[str, set[str]] = {
                str(sh_ac): {str(c).upper() for c in (cols_ac or ())}
                for sh_ac, cols_ac in (cm.get("added_period_cols") or {}).items()
            }

            diff_items = list(consensus_diff.get("items") or [])
            if diff_items:
                act_missing_items: list[dict[str, Any]] = []
                leg_missing_items: list[dict[str, Any]] = []
                for ditem in diff_items:
                    if not ditem.get("missing_rationale"):
                        continue
                    is_house_affected = False
                    if str(mode).strip().lower() == "build":
                        is_house_affected = True
                    elif not is_unchanged and round_touched_c04:
                        h_cell_ref = ditem.get("house_cell")
                        if isinstance(h_cell_ref, str) and "!" in h_cell_ref:
                            h_sh, h_crd = h_cell_ref.rsplit("!", 1)
                            h_crd_u = h_crd.upper()
                            h_node = (h_sh, h_crd_u)
                            h_col_s, _ = coordinate_from_string(h_crd_u)
                            is_house_affected = (
                                (h_node in round_touched_c04)
                                or (h_col_s.upper() in added_cols_c04.get(h_sh, set()))
                                or (_reaches_any(h_node, round_touched_c04, dep_graph, rect_graph, round_touched_c04_idx) is not None)
                            )
                        else:
                            is_house_affected = True
                    if is_house_affected:
                        act_missing_items.append(ditem)
                    else:
                        leg_missing_items.append(ditem)
                if act_missing_items:
                    _add_finding(
                        findings, "C04", "actionable",
                        f"{len(act_missing_items)} above-threshold aligned consensus diff item(s) on round-edited forecasts lack rationale",
                    )
                if leg_missing_items:
                    _add_finding(
                        findings, "C04", "baseline_legacy",
                        f"{len(leg_missing_items)} above-threshold consensus diff item(s) on untouched baseline forecasts lack rationale (baseline legacy)",
                    )
            elif int(consensus_diff.get("missing_rationale_count") or 0) > 0:
                sev_mr = "baseline_legacy" if (is_unchanged or (str(mode).strip().lower() != "build" and not round_touched_c04)) else "actionable"
                _add_finding(
                    findings, "C04", sev_mr,
                    f"{consensus_diff['missing_rationale_count']} above-threshold aligned consensus diff item(s) lack rationale",
                )

    # C05 Normalized style consistency & rightmost source notes + zero new comments
    for sh_name in target_sheets:
        c_sh = (cand_fp.get("sheets") or {}).get(sh_name)
        b_sh = (base_fp.get("sheets") or {}).get(sh_name)
        if not c_sh:
            continue
        c_cells = c_sh.get("cells") or {}
        b_cells = (b_sh.get("cells") or {}) if b_sh else {}
        c_axis = c_sh.get("period_axis") or {}
        c_cols = c_axis.get("columns") or {}
        hdr_r = c_axis.get("header_row") or 1
        note_col = c_axis.get("source_note_col")
        b_comment_coords: set[str] = set()
        b_mapped_c05: dict[str, dict[str, Any]] = {}
        for old_c, bc in b_cells.items():
            nc = model_edit.map_coord_str(cm, sh_name, old_c)
            if nc:
                b_mapped_c05[nc.upper()] = bc
                if bc.get("has_comment"):
                    b_comment_coords.add(nc.upper())

        is_data_sheet = not any(k in sh_name.lower() for k in ("readme", "changelog", "consensus"))
        is_changelog_sheet = any(k in sh_name.lower() for k in ("readme", "changelog"))
        added_cols_set = {str(c).upper() for c in (cm["added_period_cols"].get(sh_name) or ())}
        sh_touched_c05 = set(touched_cells.get(sh_name, set()))
        check_coords_c05 = set(sh_touched_c05)
        for crd in c_cells:
            cs, ri = coordinate_from_string(crd)
            if cs.upper() in added_cols_set and ri > hdr_r:
                check_coords_c05.add(crd.upper())

        for cu in sorted(check_coords_c05):
            cc = c_cells.get(cu)
            if not cc:
                continue
            if cu in sh_touched_c05 and not is_changelog_sheet and cc.get("category") == "input":
                cell_nf_pct = str((cc.get("role_norm") or {}).get("num_fmt") or "")
                raw_v_pct = cc.get("cached_value")
                if (
                    _fmt_category(cell_nf_pct) == "percent"
                    and isinstance(raw_v_pct, (int, float))
                    and not isinstance(raw_v_pct, bool)
                    and math.isfinite(float(raw_v_pct))
                    and abs(float(raw_v_pct)) > 1.5
                ):
                    pct_col_s, pct_row_i = coordinate_from_string(cu)
                    untouched_peer_vals: list[float] = []
                    all_peer_vals: list[float] = []
                    for oc, om in c_cols.items():
                        if oc.upper() == pct_col_s.upper() or om.get("kind") not in ("annual", "quarter"):
                            continue
                        peer_coord = f"{oc}{pct_row_i}".upper()
                        pc = c_cells.get(peer_coord)
                        if not pc:
                            continue
                        pv = pc.get("cached_value")
                        if isinstance(pv, (int, float)) and not isinstance(pv, bool) and math.isfinite(float(pv)):
                            f_pv = float(pv)
                            all_peer_vals.append(f_pv)
                            if peer_coord not in sh_touched_c05:
                                untouched_peer_vals.append(f_pv)
                    peer_vals_check = untouched_peer_vals if untouched_peer_vals else all_peer_vals
                    if not peer_vals_check or all(abs(v) < 1.0 for v in peer_vals_check):
                        disp_pct = _format_percent_display(float(raw_v_pct), cell_nf_pct)
                        optional_notices.append(
                            f"`{sh_name}!{cu}`：请核对单位：百分比格式单元格的值显示为 {disp_pct}（原值 {float(raw_v_pct):g}）"
                        )
            if cc.get("has_comment") and cu not in b_comment_coords:
                _add_finding(
                    findings, "C05", "actionable",
                    f"New Excel cell comment added at {sh_name}!{cu} (put notes in rightmost source column instead)",
                    sheet=sh_name, cell=cu,
                )
            if cc.get("category") == "input" and cc.get("subcategory") in ("hist_estimate", "guidance_input") and note_col:
                _, row_i = coordinate_from_string(cu)
                note_coord = f"{get_column_letter(int(note_col))}{row_i}"
                note_val = str(c_cells.get(note_coord, {}).get("cached_value") or "").strip()
                if not note_val.startswith("<"):
                    _add_finding(
                        findings, "C05", "actionable",
                        f"{cc.get('subcategory')} at {sh_name}!{cu} lacks '<' source note in rightmost column ({note_coord})",
                        sheet=sh_name, cell=cu,
                    )

            # Normalized style consistency check on touched/added period cells
            if not is_data_sheet:
                continue
            col_s, row_i = coordinate_from_string(cu)
            col_meta = c_cols.get(col_s)
            if row_i <= hdr_r or not col_meta or col_meta.get("kind") not in ("annual", "quarter"):
                continue
            rn = cc.get("role_norm") or {}
            bc = b_mapped_c05.get(cu)
            if bc and bc.get("category") == cc.get("category") and bc.get("role_norm") == rn and col_s not in added_cols_set:
                continue

            # Gather same-row peer cells of matching kind/role (excluding touched cells)
            peer_norms: list[dict[str, Any]] = []
            for oc, om in c_cols.items():
                if oc == col_s or om.get("kind") not in ("annual", "quarter"):
                    continue
                if bool(om.get("is_forecast")) != bool(col_meta.get("is_forecast")):
                    continue
                pc = c_cells.get(f"{oc}{row_i}")
                if pc and pc.get("category") == cc.get("category"):
                    peer_norms.append(pc.get("role_norm") or {})
            if not peer_norms:
                continue

            # 1. Number format category consistency (e.g. % vs number)
            peer_fmts = {_fmt_category(pn.get("num_fmt")) for pn in peer_norms if _fmt_category(pn.get("num_fmt")) != "general"}
            cur_fmt_cat = _fmt_category(rn.get("num_fmt"))
            if len(peer_fmts) == 1 and cur_fmt_cat != "general" and cur_fmt_cat not in peer_fmts:
                _add_finding(
                    findings, "C05", "actionable",
                    f"Style number format mismatch at {sh_name}!{cu}: got {rn.get('num_fmt')!r} ({cur_fmt_cat}), peers use {sorted(peer_fmts)[0]}",
                    sheet=sh_name, cell=cu,
                )

            # 2. Role color / fill consistency
            if cc.get("category") == "input":
                if col_meta.get("is_forecast"):
                    # Forecast driver input row whose peers use yellow fill FFFFC8 + blue font
                    peers_yellow = all(pn.get("fill_rgb") == model_style.ASSUMP_FILL for pn in peer_norms)
                    if peers_yellow and (rn.get("fill_rgb") != model_style.ASSUMP_FILL or rn.get("font_rgb") != model_style.ASSUMP_FONT):
                        _add_finding(
                            findings, "C05", "actionable",
                            f"Forecast driver cell {sh_name}!{cu} style drifted (font={rn.get('font_rgb')}, fill={rn.get('fill_rgb')}); peers use blue/{model_style.ASSUMP_FILL}",
                            sheet=sh_name, cell=cu,
                        )
                else:
                    # Historical actual input whose peers use blue font
                    peers_blue = all(pn.get("font_rgb") == model_style.ACTUAL_FONT for pn in peer_norms)
                    if peers_blue and rn.get("font_rgb") != model_style.ACTUAL_FONT:
                        _add_finding(
                            findings, "C05", "actionable",
                            f"Historical actual cell {sh_name}!{cu} font color {rn.get('font_rgb')} mismatches peer actual color {model_style.ACTUAL_FONT}",
                            sheet=sh_name, cell=cu,
                        )
            elif cc.get("category") == "formula" and (col_meta.get("is_forecast") or col_s in added_cols_set):
                peers_black = all(pn.get("font_rgb") == model_style.FORMULA_FONT for pn in peer_norms)
                if peers_black and rn.get("font_rgb") == model_style.ACTUAL_FONT:
                    _add_finding(
                        findings, "C05", "actionable",
                        f"Forecast/added formula cell {sh_name}!{cu} uses blue input font ({rn.get('font_rgb')}) instead of formula color {model_style.FORMULA_FONT}",
                        sheet=sh_name, cell=cu,
                    )

        # Advisory notice (non-blocking): section header fill coverage across A..end_col
        for sec in c_sh.get("section_header_rows") or ():
            last_col = int(sec.get("last_data_col") or 0)
            expected_c = int(sec.get("expected_cols") or last_col)
            if last_col <= 1 or sec.get("is_full"):
                continue
            sec_r = int(sec.get("row") or 0)
            filled_c = int(sec.get("filled_cols") or 0)
            sec_title = str(sec.get("title") or "")
            optional_notices.append(
                f"`{sh_name}!A{sec_r}`：分区标题行（{sec_title}）底色覆盖 {filled_c}/{expected_c} 列，建议延伸至整行 `A:{get_column_letter(last_col)}`"
            )

    # C06 Shifted freeze panes, column widths (added & existing) & row/col outline groups
    for sh_name in target_sheets:
        b_sh = (base_fp.get("sheets") or {}).get(sh_name)
        c_sh = (cand_fp.get("sheets") or {}).get(sh_name)
        if not c_sh:
            continue
        c_pane = c_sh.get("freeze_panes") or {}
        cur_x, cur_y = int(c_pane.get("x_split", 0)), int(c_pane.get("y_split", 0))
        c_axis = c_sh.get("period_axis") or {}
        c_cols = c_axis.get("columns") or {}
        c_hdr_r = c_axis.get("header_row")
        period_col_indices = [
            int(cm_i["col_index"])
            for cm_i in c_cols.values()
            if cm_i.get("kind") in ("annual", "quarter") and cm_i.get("col_index")
        ]
        # Advisory notice (non-blocking): freeze line extending beyond detected label columns / header row
        if len(period_col_indices) >= 2 and min(period_col_indices) >= 2 and isinstance(c_hdr_r, int) and c_hdr_r >= 1:
            label_col_count = min(period_col_indices) - 1
            if cur_x > label_col_count or cur_y > c_hdr_r:
                optional_notices.append(
                    f"`{sh_name}`：冻结线 ({cur_x}, {cur_y}) 超出标签列与表头行区域（标签列 {label_col_count}、表头第 {c_hdr_r} 行）"
                )

        if not b_sh:
            continue
        b_pane = b_sh.get("freeze_panes") or {}
        exp_x, exp_y = model_edit.expected_pane_splits(
            cm, sh_name, b_pane.get("x_split", 0), b_pane.get("y_split", 0)
        )
        if (cur_x, cur_y) != (exp_x, exp_y):
            _add_finding(
                findings, "C06", "actionable",
                f"Freeze pane drifted on {sh_name!r}: expected ({exp_x}, {exp_y}), got ({cur_x}, {cur_y})",
                sheet=sh_name,
            )

        b_layout = b_sh.get("column_layout") or {}
        c_layout = c_sh.get("column_layout") or {}
        added_cols_c06 = {str(c).upper() for c in (cm["added_period_cols"].get(sh_name) or ())}

        # 1. Existing column widths & column outline groups preserved after shift
        for old_col_l, b_cinfo in b_layout.items():
            old_ci = column_index_from_string(old_col_l)
            mapped = model_edit.map_coord(cm, sh_name, 1, old_ci)
            if mapped is None:
                continue
            new_col_l = get_column_letter(mapped[1])
            if new_col_l in added_cols_c06:
                continue
            c_cinfo = c_layout.get(new_col_l) or {}
            bw = b_cinfo.get("width")
            cw = c_cinfo.get("width")
            if bw is not None and cw is not None and abs(float(cw) - float(bw)) > 0.5:
                _add_finding(
                    findings, "C06", "actionable",
                    f"Existing column width drifted at {sh_name}!{new_col_l} (was {old_col_l}): expected {float(bw):.2f}, got {float(cw):.2f}",
                    sheet=sh_name, cell=f"{new_col_l}1",
                )
            b_ol = int(b_cinfo.get("outline_level") or 0)
            c_ol = int(c_cinfo.get("outline_level") or 0)
            if b_ol > 0 and c_ol != b_ol:
                _add_finding(
                    findings, "C06", "actionable",
                    f"Column outline group lost/changed at {sh_name}!{new_col_l} (was {old_col_l}): expected outlineLevel={b_ol}, got {c_ol}",
                    sheet=sh_name, cell=f"{new_col_l}1",
                )

        # 2. Row outline groups preserved after shift
        b_rgroups = b_sh.get("row_groups") or {}
        c_rgroups = c_sh.get("row_groups") or {}
        for old_r_s, b_rinfo in b_rgroups.items():
            b_ol = int(b_rinfo.get("outline_level") or 0)
            if b_ol <= 0:
                continue
            mapped_r = model_edit.map_coord(cm, sh_name, int(old_r_s), 1)
            if mapped_r is None:
                continue
            new_r = mapped_r[0]
            c_ol = int((c_rgroups.get(str(new_r)) or {}).get("outline_level") or 0)
            if c_ol != b_ol:
                _add_finding(
                    findings, "C06", "actionable",
                    f"Row outline group lost/changed at {sh_name}!row {new_r} (was row {old_r_s}): expected outlineLevel={b_ol}, got {c_ol}",
                    sheet=sh_name, cell=f"A{new_r}",
                )

        # 3. Added period column width consistency (±0.5 per §8.7)
        for added_c in cm["added_period_cols"].get(sh_name) or ():
            ac_u = str(added_c).upper()
            w_new = (c_layout.get(ac_u) or {}).get("width")
            if w_new is None:
                continue
            ac_kind = (c_cols.get(ac_u) or {}).get("kind")
            peer_widths = [
                float((c_layout.get(oc) or {}).get("width"))
                for oc, om in c_cols.items()
                if oc != ac_u and om.get("kind") == ac_kind and (c_layout.get(oc) or {}).get("width") is not None
            ]
            if peer_widths:
                peer_med = sorted(peer_widths)[len(peer_widths) // 2]
                if abs(float(w_new) - peer_med) > 0.5:
                    _add_finding(
                        findings, "C06", "actionable",
                        f"Added period column {sh_name}!{ac_u} width {w_new:.2f} deviates from peer width {peer_med:.2f} (>0.5)",
                        sheet=sh_name, cell=f"{ac_u}1",
                    )

    # C07 Unit label, summary sheet formulas & valuation sheet FY reference sync
    val_sheets = [s for s in target_sheets if any(k in s.lower() for k in ("valuation", "sotp"))]
    if not val_sheets:
        _add_finding(findings, "C07", "not_applicable", "No Valuation / SOTP sheet present")

    # Index target Model sheet period columns for Valuation FY reference verification
    model_col_periods: dict[str, dict[str, str]] = {}
    base_model_col_periods: dict[str, dict[str, str]] = {}
    for m_sh in target_sheets:
        if m_sh.lower().startswith("model"):
            m_cols = ((cand_fp.get("sheets") or {}).get(m_sh, {}).get("period_axis") or {}).get("columns") or {}
            model_col_periods[m_sh] = {
                cl.upper(): str(cm_i.get("normalized") or cm_i.get("raw") or "").upper()
                for cl, cm_i in m_cols.items()
                if cm_i.get("kind") in ("annual", "quarter")
            }
            bm_cols = ((base_fp.get("sheets") or {}).get(m_sh, {}).get("period_axis") or {}).get("columns") or {}
            base_model_col_periods[m_sh] = {
                cl.upper(): str(bm_i.get("normalized") or bm_i.get("raw") or "").upper()
                for cl, bm_i in bm_cols.items()
                if bm_i.get("kind") in ("annual", "quarter")
            }

    for sh_name in target_sheets:
        c_sh = (cand_fp.get("sheets") or {}).get(sh_name)
        b_sh = (base_fp.get("sheets") or {}).get(sh_name)
        if not c_sh:
            continue
        if sh_name.lower().startswith("model") and not (c_sh.get("period_axis") or {}).get("unit_text"):
            b_missing_unit = bool(b_sh and not (b_sh.get("period_axis") or {}).get("unit_text"))
            sev = "baseline_legacy" if (b_missing_unit and mode != "build") else "actionable"
            _add_finding(findings, "C07", sev, f"Missing unit header (A1) on {sh_name!r}", sheet=sh_name, cell="A1")
        if any(k in sh_name.lower() for k in ("key metrics", "valuation", "sotp")):
            for cu in sorted(touched_cells.get(sh_name, set())):
                cc = (c_sh.get("cells") or {}).get(cu)
                _, row_i = coordinate_from_string(cu)
                if cc and row_i > 1 and cc.get("category") == "input" and cc.get("subcategory") not in ("driver_input", "guidance_input"):
                    _add_finding(
                        findings, "C07", "actionable",
                        f"Summary/Valuation cell {sh_name}!{cu} is a constant instead of a cross-sheet formula",
                        sheet=sh_name, cell=cu,
                    )
            # Verify Valuation/SOTP period columns reference matching fiscal years on Model sheets
            if any(k in sh_name.lower() for k in ("valuation", "sotp")):
                v_axis = c_sh.get("period_axis") or {}
                v_cols = v_axis.get("columns") or {}
                v_hdr_r = v_axis.get("header_row") or 1
                bv_cells = (b_sh.get("cells") or {}) if b_sh else {}
                bv_cols = ((b_sh.get("period_axis") or {}).get("columns") or {}) if b_sh else {}
                b_mapped_v: dict[str, tuple[str, dict[str, Any]]] = {}
                for old_vc, bvc in bv_cells.items():
                    nvc = model_edit.map_coord_str(cm, sh_name, old_vc)
                    if nvc:
                        b_mapped_v[nvc.upper()] = (old_vc.upper(), bvc)

                for coord, cc in (c_sh.get("cells") or {}).items():
                    cu = coord.upper()
                    v_col_s, v_row_i = coordinate_from_string(cu)
                    if v_row_i <= v_hdr_r or cc.get("category") != "formula":
                        continue
                    v_cm = v_cols.get(v_col_s)
                    if not v_cm or v_cm.get("kind") not in ("annual", "quarter"):
                        continue
                    v_norm = str(v_cm.get("normalized") or v_cm.get("raw") or "").upper()
                    refs = model_fingerprint.extract_formula_refs(cc.get("formula") or "", sh_name)
                    for rsh, rcrd in refs:
                        if rsh not in model_col_periods:
                            continue
                        rcol_s, _ = coordinate_from_string(rcrd.upper())
                        m_norm = model_col_periods[rsh].get(rcol_s.upper())
                        if m_norm and v_norm and m_norm != v_norm:
                            # Check if baseline already had the exact same FY mismatch
                            was_legacy_fy = False
                            bp = b_mapped_v.get(cu)
                            if bp and cu not in touched_cells.get(sh_name, set()):
                                b_old_c, b_vc = bp
                                b_col_s, _ = coordinate_from_string(b_old_c)
                                b_vnorm = str((bv_cols.get(b_col_s) or {}).get("normalized") or "").upper()
                                b_refs = model_fingerprint.extract_formula_refs(b_vc.get("formula") or "", sh_name)
                                for brsh, brcrd in b_refs:
                                    if brsh in base_model_col_periods:
                                        bm_norm = base_model_col_periods[brsh].get(coordinate_from_string(brcrd.upper())[0].upper())
                                        if bm_norm and b_vnorm and bm_norm != b_vnorm:
                                            was_legacy_fy = True
                            _add_finding(
                                findings, "C07", "baseline_legacy" if was_legacy_fy else "actionable",
                                f"Valuation cell {sh_name}!{cu} ({v_norm}) references {rsh}!{rcrd} ({m_norm}) — fiscal period mismatch",
                                sheet=sh_name, cell=cu,
                            )
                            break

    # C08 Newly disclosed period required items, historical preservation & forecast blank discipline
    for sh_name in target_sheets:
        b_sh = (base_fp.get("sheets") or {}).get(sh_name)
        c_sh = (cand_fp.get("sheets") or {}).get(sh_name)
        if not c_sh:
            continue
        c_cells = c_sh.get("cells") or {}
        c_axis = c_sh.get("period_axis") or {}
        c_cols = c_axis.get("columns") or {}
        hdr_r = c_axis.get("header_row") or 1
        note_col = c_axis.get("source_note_col")

        if b_sh:
            b_cols = (b_sh.get("period_axis") or {}).get("columns") or {}
            for old_coord, bc in (b_sh.get("cells") or {}).items():
                col_s, row_i = coordinate_from_string(old_coord)
                if row_i <= hdr_r:
                    continue
                bm = b_cols.get(col_s)
                if bm and bm.get("kind") in ("annual", "quarter") and not bm.get("is_forecast"):
                    if bc.get("cached_value") is not None:
                        nc = model_edit.map_coord_str(cm, sh_name, old_coord)
                        if nc and nc.upper() not in c_cells:
                            _add_finding(
                                findings, "C08", "actionable",
                                f"Historical value at {sh_name}!{nc} (was {old_coord}) was cleared",
                                sheet=sh_name, cell=nc,
                            )

        # Newly disclosed period (rollover_actual_cols) required items check
        roll_cols_c08 = [str(c).upper() for c in (cm["rollover_actual_cols"].get(sh_name) or ())]
        if roll_cols_c08 and sh_name.lower().startswith("model"):
            anchors_c08 = c_sh.get("semantic_anchors") or {}
            core_rows = {
                int(r) for r in (
                    anchors_c08.get("total_revenue_row"),
                    anchors_c08.get("gross_profit_row"),
                    anchors_c08.get("operating_income_row"),
                    anchors_c08.get("net_income_row"),
                    anchors_c08.get("eps_row"),
                    anchors_c08.get("total_assets_row"),
                    anchors_c08.get("ending_cash_row"),
                )
                if r is not None
            }
            q_cols_sorted = sorted(
                [(int(m["col_index"]), cl) for cl, m in c_cols.items() if m.get("kind") == "quarter"],
                key=lambda x: x[0],
            )
            q_col_pos = {cl: idx for idx, (_, cl) in enumerate(q_cols_sorted)}
            lim_c08 = c_sh.get("line_item_map") or {}
            for rc in roll_cols_c08:
                pos = q_col_pos.get(rc)
                prev_q = q_cols_sorted[pos - 1][1] if (pos is not None and pos > 0) else None
                for row_s, rmeta in lim_c08.items():
                    r_idx = int(row_s)
                    if r_idx <= hdr_r:
                        continue
                    # Only require rows that were populated in the immediately prior quarter
                    if prev_q and f"{prev_q}{r_idx}" not in c_cells:
                        continue
                    cur_c = c_cells.get(f"{rc}{r_idx}")
                    if cur_c is None or (cur_c.get("formula") is None and cur_c.get("cached_value") is None):
                        has_note = False
                        if note_col:
                            nv = str(c_cells.get(f"{get_column_letter(int(note_col))}{r_idx}", {}).get("cached_value") or "").strip()
                            has_note = bool(nv)
                        if r_idx in core_rows:
                            _add_finding(
                                findings, "C08", "actionable",
                                f"Core newly disclosed line item {rmeta.get('label')!r} is blank at {sh_name}!{rc}{r_idx}",
                                sheet=sh_name, cell=f"{rc}{r_idx}",
                            )
                        elif not rmeta.get("is_subtotal_or_ratio") and not has_note:
                            _add_finding(
                                findings, "C08", "missing_evidence",
                                f"Disclosed detail item {rmeta.get('label')!r} is blank in rollover column {sh_name}!{rc}{r_idx} without note",
                                sheet=sh_name, cell=f"{rc}{r_idx}",
                            )

        lim_c08_bare = c_sh.get("line_item_map") or {}
        base_forecast_zero_cells: set[str] = set()
        if has_distinct_baseline and b_sh:
            b_cols_c08 = (b_sh.get("period_axis") or {}).get("columns") or {}
            b_hdr_r_c08 = int((b_sh.get("period_axis") or {}).get("header_row") or 1)
            for old_coord, bc in (b_sh.get("cells") or {}).items():
                b_col_s, b_row_i = coordinate_from_string(old_coord.upper())
                if b_row_i <= b_hdr_r_c08:
                    continue
                b_cm = b_cols_c08.get(b_col_s)
                if (
                    b_cm
                    and b_cm.get("kind") in ("annual", "quarter")
                    and b_cm.get("is_forecast")
                    and bc.get("category") == "input"
                    and isinstance(bc.get("cached_value"), (int, float))
                    and not isinstance(bc.get("cached_value"), bool)
                    and float(bc["cached_value"]) == 0.0
                ):
                    mapped_c = model_edit.map_coord_str(cm, sh_name, old_coord)
                    if mapped_c:
                        base_forecast_zero_cells.add(mapped_c.upper())

        for cu in sorted(touched_cells.get(sh_name, set())):
            cc = c_cells.get(cu)
            if not cc:
                continue
            col_s, row_i = coordinate_from_string(cu)
            cm_col = c_cols.get(col_s)
            if cm_col and cm_col.get("is_forecast") and cc.get("category") == "input":
                if (
                    isinstance(cc.get("cached_value"), (int, float))
                    and not isinstance(cc.get("cached_value"), bool)
                    and float(cc["cached_value"]) == 0.0
                ):
                    cell_nf = str((cc.get("role_norm") or {}).get("num_fmt") or "")
                    row_meta_c08 = lim_c08_bare.get(str(row_i)) or {}
                    row_lbl_c08 = str(row_meta_c08.get("label") or "")
                    fmt_cat_c08 = _fmt_category(cell_nf)
                    row_fmt_cat_c08 = _fmt_category(row_meta_c08.get("num_fmt"))
                    is_pct_or_ratio_zero = (fmt_cat_c08 == "percent") or (
                        fmt_cat_c08 != "number"
                        and row_fmt_cat_c08 != "number"
                        and bool(_C08_RATIO_LABEL_RE.search(row_lbl_c08))
                    )
                    if is_pct_or_ratio_zero or cu in base_forecast_zero_cells:
                        continue
                    has_note = False
                    if note_col:
                        nv = str(c_cells.get(f"{get_column_letter(int(note_col))}{row_i}", {}).get("cached_value") or "").strip()
                        has_note = bool(nv)
                    if not has_note:
                        _add_finding(
                            findings, "C08", "actionable",
                            f"Bare 0 forecast input without explanatory note at {sh_name}!{cu}",
                            sheet=sh_name, cell=cu,
                        )

    # C09 Balance Sheet balance & cash bridge; C10 Annual=Quarterly; C11 Group=Segments; C12 Cash/Share rollforward
    # Prompt R3 #3 / Codex #5 / Grok #2: compare EVERY discrepancy item-by-item against the shifted baseline;
    # pre-existing discrepancies of equal or smaller magnitude stay baseline_legacy even when another cell in the column was edited!
    # Codex R3 #4: when recalc failed (timeout / no artifact), numerical balance checks touching any affected
    # unrecalculated formula cell are classified as missing_evidence (NOT actionable), while formula/structure checks stay actionable!
    is_template_build = (
        str(mode).strip().lower() == "build"
        or bool(cm.get("from_default_template"))
        or model_edit._is_empty_cache_template(base_fp)
    )
    recalc_st = str(((cm.get("recalc_result") or {}).get("status") or "")).strip().lower()
    recalc_failed = (recalc_st in ("recalc_failed", "incomplete")) or (
        "recalc" in {s.strip().lower() for s in (failed_stages or ())}
    )
    touched_nodes_recalc: set[tuple[str, str]] = {
        (sh, crd.upper()) for sh, crds in touched_cells.items() for crd in crds
    }
    for sh_tf, crds_tf in (cm.get("touched_formula_cells") or {}).items():
        for crd_tf in (crds_tf or ()):
            touched_nodes_recalc.add((str(sh_tf), str(crd_tf).upper()))
    added_cols_recalc: dict[str, set[str]] = {
        str(sh_ac): {str(c).upper() for c in (cols_ac or ())}
        for sh_ac, cols_ac in (cm.get("added_period_cols") or {}).items()
    }
    touched_idx_recalc = _index_target_coords(touched_nodes_recalc) if recalc_failed else {}
    _stale_formula_cache: dict[tuple[str, str], bool] = {}

    def _is_stale_unrecalculated_formula(sh: str, coord: str) -> bool:
        if not recalc_failed:
            return False
        cu = coord.upper()
        node = (sh, cu)
        cached = _stale_formula_cache.get(node)
        if cached is not None:
            return cached
        c_meta = ((cand_fp.get("sheets") or {}).get(sh, {}).get("cells") or {}).get(cu)
        if not c_meta or c_meta.get("category") != "formula":
            _stale_formula_cache[node] = False
            return False
        col_s, _ = coordinate_from_string(cu)
        is_aff = (
            (node in touched_nodes_recalc)
            or (col_s.upper() in added_cols_recalc.get(sh, set()))
            or (_reaches_any(node, touched_nodes_recalc, dep_graph, rect_graph, touched_idx_recalc) is not None)
        )
        _stale_formula_cache[node] = is_aff
        return is_aff

    def _classify_discrepancy(
        cand_diff: float,
        base_diff: float | None,
        tol: float,
        base_tol: float | None = None,
        participating_cells: list[tuple[str, str]] | None = None,
    ) -> str:
        if base_diff is not None:
            bt = base_tol if base_tol is not None else tol
            if abs(base_diff) > bt and abs(cand_diff) <= abs(base_diff) + max(1e-6, 1e-6 * abs(base_diff)):
                return "baseline_legacy"
        if recalc_failed and participating_cells:
            if any(_is_stale_unrecalculated_formula(sh, crd) for sh, crd in participating_cells):
                return "missing_evidence"
        return "actionable"

    for sh_name in target_sheets:
        if not sh_name.lower().startswith("model"):
            continue
        c_sh = (cand_fp.get("sheets") or {}).get(sh_name)
        if not c_sh:
            continue
        c_axis = c_sh.get("period_axis") or {}
        c_cols = c_axis.get("columns") or {}
        unit_scale = float(c_axis.get("unit_scale") or 1.0)
        c_cells = c_sh.get("cells") or {}
        anchors = c_sh.get("semantic_anchors") or {}
        lim = c_sh.get("line_item_map") or {}
        sh_tcols = touched_cols.get(sh_name, set())

        b_sh_m = (base_fp.get("sheets") or {}).get(sh_name)
        b_cells_m: dict[str, dict[str, Any]] = {}
        if b_sh_m:
            for old_c, bc in (b_sh_m.get("cells") or {}).items():
                nc = model_edit.map_coord_str(cm, sh_name, old_c)
                if nc:
                    b_cells_m[nc.upper()] = bc

        def _val(col_l: str, row_idx: int | None) -> float | None:
            if row_idx is None:
                return None
            v = c_cells.get(f"{col_l}{row_idx}", {}).get("cached_value")
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        def _b_val(col_l: str, row_idx: int | None) -> float | None:
            if row_idx is None:
                return None
            v = b_cells_m.get(f"{col_l}{row_idx}", {}).get("cached_value")
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

        # --- C09 Balance Sheet ---
        ta_r = anchors.get("total_assets_row")
        tle_r = anchors.get("total_liab_equity_row")
        tl_r = anchors.get("total_liabilities_row")
        te_r = anchors.get("total_equity_row")
        if ta_r is None or (tle_r is None and (tl_r is None or te_r is None)):
            _add_finding(findings, "C09", "missing_evidence", f"Missing Balance Sheet total anchor rows on {sh_name!r}", sheet=sh_name)
        else:
            for col_l, cinfo in c_cols.items():
                if cinfo.get("kind") not in ("annual", "quarter"):
                    continue
                ta = _val(col_l, ta_r)
                tle = _val(col_l, tle_r)
                bs_parts: list[tuple[str, str]] = [(sh_name, f"{col_l}{ta_r}")]
                if tle is not None and tle_r is not None:
                    bs_parts.append((sh_name, f"{col_l}{tle_r}"))
                if tle is None and tl_r is not None and te_r is not None:
                    tl, te = _val(col_l, tl_r), _val(col_l, te_r)
                    if tl is not None and te is not None:
                        tle = tl + te
                        bs_parts.extend([(sh_name, f"{col_l}{tl_r}"), (sh_name, f"{col_l}{te_r}")])
                if ta is not None and tle is not None:
                    tol = _unit_tolerance(unit_scale, ta)
                    cand_diff = ta - tle
                    if abs(cand_diff) > tol:
                        b_ta = _b_val(col_l, ta_r)
                        b_tle = _b_val(col_l, tle_r)
                        if b_tle is None and tl_r is not None and te_r is not None:
                            btl, bte = _b_val(col_l, tl_r), _b_val(col_l, te_r)
                            if btl is not None and bte is not None:
                                b_tle = btl + bte
                        base_diff = (b_ta - b_tle) if (b_ta is not None and b_tle is not None) else None
                        b_tol = _unit_tolerance(unit_scale, b_ta) if b_ta is not None else tol
                        sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=bs_parts)
                        suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                        _add_finding(
                            findings, "C09", sev,
                            f"Balance sheet out of balance at {sh_name}!{col_l}: Assets={ta:.2f} vs L+E={tle:.2f} (diff={cand_diff:+.2f}){suffix}",
                            sheet=sh_name, cell=f"{col_l}{ta_r}",
                        )
        # Cash bridge (CF ending cash vs BS cash) — honor restricted cash/deposit bridge rows or notes
        ec_r, bsc_r = anchors.get("ending_cash_row"), anchors.get("bs_cash_row")
        note_col_m = c_axis.get("source_note_col")
        bridge_rows = [
            int(rs) for rs, rm in lim.items()
            if re.search(r"(?:restricted\s+cash|time\s+deposit|short[\-\s]?term\s+inv|cash\s+bridge|受限现金|定期存款|桥接)", str(rm.get("label") or ""), re.IGNORECASE)
        ]

        def _row_note(row_idx: int | None) -> str:
            if row_idx is None or note_col_m is None:
                return ""
            return str(c_cells.get(f"{get_column_letter(int(note_col_m))}{row_idx}", {}).get("cached_value") or "").strip()

        if ec_r is not None and bsc_r is not None:
            for col_l, cinfo in c_cols.items():
                if cinfo.get("kind") not in ("annual", "quarter"):
                    continue
                ec, bsc = _val(col_l, ec_r), _val(col_l, bsc_r)
                if ec is not None and bsc is not None:
                    tol = _unit_tolerance(unit_scale, max(abs(ec), abs(bsc)))
                    cand_diff = ec - bsc
                    if abs(cand_diff) > tol:
                        # Check if a bridge row reconciles the difference
                        bridge_vals = [_val(col_l, br) for br in bridge_rows]
                        bridge_sum = sum(v for v in bridge_vals if v is not None)
                        reconciled_by_row = bool(
                            bridge_rows
                            and any(v is not None for v in bridge_vals)
                            and (abs(ec - (bsc + bridge_sum)) <= tol or abs(ec - (bsc - bridge_sum)) <= tol)
                        )
                        reconciled_by_note = _has_reconcile_note(_row_note(ec_r)) or _has_reconcile_note(_row_note(bsc_r))
                        if reconciled_by_row or reconciled_by_note:
                            continue
                        b_ec, b_bsc = _b_val(col_l, ec_r), _b_val(col_l, bsc_r)
                        base_diff = (b_ec - b_bsc) if (b_ec is not None and b_bsc is not None) else None
                        b_tol = _unit_tolerance(unit_scale, max(abs(b_ec), abs(b_bsc))) if (b_ec is not None and b_bsc is not None) else tol
                        cb_parts = [(sh_name, f"{col_l}{ec_r}"), (sh_name, f"{col_l}{bsc_r}")] + [
                            (sh_name, f"{col_l}{br}") for br in bridge_rows
                        ]
                        sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=cb_parts)
                        suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                        _add_finding(
                            findings, "C09", sev,
                            f"Cash bridge mismatch at {sh_name}!{col_l}: CF Ending Cash={ec:.2f} vs BS Cash={bsc:.2f}{suffix}",
                            sheet=sh_name, cell=f"{col_l}{bsc_r}",
                        )

        # --- C10 Semantic line-item Annual == Quarterly aggregation (incl. ratio & EPS formulas) ---
        base_lim_m: dict[int, dict[str, Any]] = {}
        if has_distinct_baseline and b_sh_m:
            for old_rs, b_rm in (b_sh_m.get("line_item_map") or {}).items():
                mapped_r = model_edit.map_coord(cm, sh_name, int(old_rs), 1)
                if mapped_r is not None:
                    base_lim_m[mapped_r[0]] = b_rm
        ann_q_map = c_axis.get("annual_sum_quarters") or {}
        for row_s, rmeta in sorted(lim.items(), key=lambda kv: int(kv[0])):
            r_idx = int(row_s)
            rtype = rmeta.get("row_type")
            b_rmeta = base_lim_m.get(r_idx)
            if b_rmeta and b_rmeta.get("row_type") == "flow" and rtype != "reconciliation":
                if rmeta.get("semantic_type") is None or rtype in ("ending_balance", "average", "not_applicable"):
                    rtype = "flow"
            if rtype == "missing_evidence":
                _add_finding(
                    findings, "C10", "missing_evidence",
                    f"Row {r_idx} ({rmeta.get('label')}) line-item semantic conflict: {rmeta.get('conflict_reason')}",
                    sheet=sh_name, cell=f"D{r_idx}",
                )
                continue
            if rtype in ("not_applicable", "dedup_kpi", "reconciliation"):
                continue
            for ann_col, q_cols in ann_q_map.items():
                # Only check annual columns in round scope (annual col or any constituent quarter touched)
                if ann_col not in sh_tcols and not any(q in sh_tcols for q in q_cols):
                    continue
                if rtype in ("ratio", "eps"):
                    ann_coord = f"{ann_col}{r_idx}"
                    ann_cell = c_cells.get(ann_coord)
                    if not ann_cell:
                        continue
                    b_ann = b_cells_m.get(ann_coord)
                    ann_f = str(ann_cell.get("formula") or "")
                    if ann_cell.get("category") != "formula":
                        is_fc_ann = bool((c_cols.get(ann_col) or {}).get("is_forecast"))
                        if is_fc_ann or (ann_coord in touched_cells.get(sh_name, set())):
                            was_legacy_c = bool(b_ann and b_ann.get("category") != "formula" and ann_coord not in touched_cells.get(sh_name, set()))
                            _add_finding(
                                findings, "C10", "baseline_legacy" if was_legacy_c else "actionable",
                                f"Annual {rtype} cell {sh_name}!{ann_coord} ({rmeta.get('label')}) is not a formula",
                                sheet=sh_name, cell=ann_coord,
                            )
                        continue
                    # Reject annual ratio/EPS summing or averaging quarterly cells instead of annual numerator/denominator
                    up_f = ann_f.upper().replace("$", "").replace(" ", "")
                    q1, q4 = q_cols[0].upper(), q_cols[-1].upper()
                    bad_q_agg = (
                        f"SUM({q1}{r_idx}:{q4}{r_idx})" in up_f
                        or f"AVERAGE({q1}{r_idx}:{q4}{r_idx})" in up_f
                        or f"AVG({q1}{r_idx}:{q4}{r_idx})" in up_f
                        or (all(f"{q.upper()}{r_idx}" in up_f for q in q_cols) and "+" in up_f and "/" not in up_f)
                    )
                    if bad_q_agg:
                        was_legacy_agg = bool(
                            b_ann
                            and _norm_formula(b_ann.get("formula")) == _norm_formula(ann_f)
                            and ann_coord not in touched_cells.get(sh_name, set())
                        )
                        _add_finding(
                            findings, "C10", "baseline_legacy" if was_legacy_agg else "actionable",
                            f"Annual {rtype} cell {sh_name}!{ann_coord} ({rmeta.get('label')}) aggregates quarters ({ann_f}) instead of computing from annual column",
                            sheet=sh_name, cell=ann_coord,
                        )
                    continue

                ann_val = _val(ann_col, r_idx)
                q_vals = [_val(q, r_idx) for q in q_cols]
                if ann_val is None or any(v is None for v in q_vals):
                    continue
                q_floats = [float(v) for v in q_vals if v is not None]
                b_ann_val = _b_val(ann_col, r_idx)
                b_q_vals = [_b_val(q, r_idx) for q in q_cols]
                has_base_q = b_ann_val is not None and all(v is not None for v in b_q_vals)
                b_q_floats = [float(v) for v in b_q_vals if v is not None] if has_base_q else []
                c10_parts = [(sh_name, f"{ann_col}{r_idx}")] + [(sh_name, f"{q}{r_idx}") for q in q_cols]

                if rtype == "flow":
                    q_sum = sum(q_floats)
                    tol = _unit_tolerance(unit_scale, q_sum)
                    cand_diff = ann_val - q_sum
                    if abs(cand_diff) > tol:
                        base_diff = (b_ann_val - sum(b_q_floats)) if has_base_q and b_ann_val is not None else None
                        b_tol = _unit_tolerance(unit_scale, sum(b_q_floats)) if has_base_q else tol
                        sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=c10_parts)
                        suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                        _add_finding(
                            findings, "C10", sev,
                            f"Flow annual sum mismatch at {sh_name}!{ann_col}{r_idx} ({rmeta.get('label')}): annual={ann_val:.2f} vs sum({q_cols})={q_sum:.2f}{suffix}",
                            sheet=sh_name, cell=f"{ann_col}{r_idx}",
                        )
                elif rtype == "ending_balance":
                    q4_val = q_floats[-1]
                    tol = _unit_tolerance(unit_scale, q4_val)
                    cand_diff = ann_val - q4_val
                    if abs(cand_diff) > tol:
                        base_diff = (b_ann_val - b_q_floats[-1]) if has_base_q and b_ann_val is not None else None
                        b_tol = _unit_tolerance(unit_scale, b_q_floats[-1]) if has_base_q else tol
                        sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=c10_parts)
                        suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                        _add_finding(
                            findings, "C10", sev,
                            f"Ending balance annual mismatch at {sh_name}!{ann_col}{r_idx} ({rmeta.get('label')}): annual={ann_val:.2f} vs Q4({q_cols[-1]})={q4_val:.2f}{suffix}",
                            sheet=sh_name, cell=f"{ann_col}{r_idx}",
                        )
                elif rtype == "average":
                    q_avg = sum(q_floats) / 4.0
                    tol = _unit_tolerance(unit_scale, q_avg)
                    cand_diff = ann_val - q_avg
                    if abs(cand_diff) > tol:
                        b_avg = sum(b_q_floats) / 4.0 if has_base_q else 0.0
                        base_diff = (b_ann_val - b_avg) if has_base_q and b_ann_val is not None else None
                        b_tol = _unit_tolerance(unit_scale, b_avg) if has_base_q else tol
                        sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=c10_parts)
                        suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                        _add_finding(
                            findings, "C10", sev,
                            f"Average KPI annual mismatch at {sh_name}!{ann_col}{r_idx}: annual={ann_val:.2f} vs avg={q_avg:.2f}{suffix}",
                            sheet=sh_name, cell=f"{ann_col}{r_idx}",
                        )

        # --- C11 Group == Segments + Unallocated & Eliminations (Operating Profit & Segment Revenue) ---
        grp_op_r = anchors.get("operating_income_row")
        seg_op_rows = list(anchors.get("segment_op_rows") or [])
        seg_unalloc_r = anchors.get("segment_unalloc_row")
        grp_rev_r = anchors.get("total_revenue_row")
        seg_rev_rows = list(anchors.get("segment_rev_rows") or [])
        seg_rev_elim_r = anchors.get("segment_rev_elim_row")

        if not seg_op_rows and not seg_rev_rows:
            _add_finding(findings, "C11", "not_applicable", f"No segment reporting rows on {sh_name!r}", sheet=sh_name)
        else:
            if seg_op_rows:
                if grp_op_r is None:
                    _add_finding(findings, "C11", "missing_evidence", f"Missing Group Operating Income anchor on {sh_name!r}", sheet=sh_name)
                else:
                    for col_l, cinfo in c_cols.items():
                        if cinfo.get("kind") not in ("annual", "quarter"):
                            continue
                        g_op = _val(col_l, grp_op_r)
                        s_vals = [_val(col_l, sr) for sr in seg_op_rows]
                        if g_op is None or any(v is None for v in s_vals):
                            continue
                        unalloc = _val(col_l, seg_unalloc_r) if seg_unalloc_r is not None else 0.0
                        seg_sum = sum(float(v) for v in s_vals if v is not None) + float(unalloc or 0.0)
                        tol = _unit_tolerance(unit_scale, g_op)
                        cand_diff = g_op - seg_sum
                        if abs(cand_diff) > tol:
                            if _has_reconcile_note(_row_note(grp_op_r)):
                                continue
                            b_g_op = _b_val(col_l, grp_op_r)
                            b_s_vals = [_b_val(col_l, sr) for sr in seg_op_rows]
                            if b_g_op is not None and all(v is not None for v in b_s_vals):
                                b_unalloc = _b_val(col_l, seg_unalloc_r) if seg_unalloc_r is not None else 0.0
                                b_seg_sum = sum(float(v) for v in b_s_vals if v is not None) + float(b_unalloc or 0.0)
                                base_diff: float | None = b_g_op - b_seg_sum
                                b_tol = _unit_tolerance(unit_scale, b_g_op)
                            else:
                                base_diff = None
                                b_tol = tol
                            op_parts = [(sh_name, f"{col_l}{grp_op_r}")] + [(sh_name, f"{col_l}{sr}") for sr in seg_op_rows]
                            if seg_unalloc_r is not None:
                                op_parts.append((sh_name, f"{col_l}{seg_unalloc_r}"))
                            sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=op_parts)
                            suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                            _add_finding(
                                findings, "C11", sev,
                                f"Group vs Segment Operating Profit disconnect at {sh_name}!{col_l}{grp_op_r}: Group={g_op:.2f} vs Segments+Unalloc={seg_sum:.2f} (diff={cand_diff:+.2f}){suffix}",
                                sheet=sh_name, cell=f"{col_l}{grp_op_r}",
                            )
            if seg_rev_rows and grp_rev_r is not None:
                for col_l, cinfo in c_cols.items():
                    if cinfo.get("kind") not in ("annual", "quarter"):
                        continue
                    g_rev = _val(col_l, grp_rev_r)
                    sr_vals = [_val(col_l, sr) for sr in seg_rev_rows]
                    if g_rev is None or any(v is None for v in sr_vals):
                        continue
                    rev_elim = _val(col_l, seg_rev_elim_r) if seg_rev_elim_r is not None else 0.0
                    seg_rev_sum = sum(float(v) for v in sr_vals if v is not None) + float(rev_elim or 0.0)
                    tol = _unit_tolerance(unit_scale, g_rev)
                    cand_diff = g_rev - seg_rev_sum
                    if abs(cand_diff) > tol:
                        if _has_reconcile_note(_row_note(grp_rev_r)):
                            continue
                        b_g_rev = _b_val(col_l, grp_rev_r)
                        b_sr_vals = [_b_val(col_l, sr) for sr in seg_rev_rows]
                        if b_g_rev is not None and all(v is not None for v in b_sr_vals):
                            b_elim = _b_val(col_l, seg_rev_elim_r) if seg_rev_elim_r is not None else 0.0
                            b_seg_rev_sum = sum(float(v) for v in b_sr_vals if v is not None) + float(b_elim or 0.0)
                            base_diff = b_g_rev - b_seg_rev_sum
                            b_tol = _unit_tolerance(unit_scale, b_g_rev)
                        else:
                            base_diff = None
                            b_tol = tol
                        rev_parts = [(sh_name, f"{col_l}{grp_rev_r}")] + [(sh_name, f"{col_l}{sr}") for sr in seg_rev_rows]
                        if seg_rev_elim_r is not None:
                            rev_parts.append((sh_name, f"{col_l}{seg_rev_elim_r}"))
                        sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=rev_parts)
                        suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                        _add_finding(
                            findings, "C11", sev,
                            f"Group vs Segment Revenue disconnect at {sh_name}!{col_l}{grp_rev_r}: Group={g_rev:.2f} vs Segments+Elim={seg_rev_sum:.2f} (diff={cand_diff:+.2f}){suffix}",
                            sheet=sh_name, cell=f"{col_l}{grp_rev_r}",
                        )

        # --- C12 Cash & Share rollforward ---
        bc_r, nc_r = anchors.get("beginning_cash_row"), anchors.get("net_change_cash_row")
        q_ordered = sorted(
            [(m["col_index"], col_l, m) for col_l, m in c_cols.items() if m.get("kind") == "quarter"],
            key=lambda x: x[0],
        )
        if bc_r is None or nc_r is None or ec_r is None:
            _add_finding(findings, "C12", "missing_evidence", f"Missing cash rollforward anchors on {sh_name!r}", sheet=sh_name)
        else:
            for idx_q, (_, col_l, cinfo) in enumerate(q_ordered):
                bc, nc_v, ec = _val(col_l, bc_r), _val(col_l, nc_r), _val(col_l, ec_r)
                if bc is not None and nc_v is not None and ec is not None:
                    tol = _unit_tolerance(unit_scale, ec)
                    cand_diff = (bc + nc_v) - ec
                    if abs(cand_diff) > tol:
                        b_bc, b_nc, b_ec = _b_val(col_l, bc_r), _b_val(col_l, nc_r), _b_val(col_l, ec_r)
                        base_diff = ((b_bc + b_nc) - b_ec) if (b_bc is not None and b_nc is not None and b_ec is not None) else None
                        b_tol = _unit_tolerance(unit_scale, b_ec) if b_ec is not None else tol
                        cr_parts = [(sh_name, f"{col_l}{bc_r}"), (sh_name, f"{col_l}{nc_r}"), (sh_name, f"{col_l}{ec_r}")]
                        sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=cr_parts)
                        suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                        _add_finding(
                            findings, "C12", sev,
                            f"Cash rollforward broken at {sh_name}!{col_l}{ec_r}: Beg({bc:.2f}) + Chg({nc_v:.2f}) != End({ec:.2f}){suffix}",
                            sheet=sh_name, cell=f"{col_l}{ec_r}",
                        )
                if idx_q > 0:
                    prev_col_l = q_ordered[idx_q - 1][1]
                    prev_ec = _val(prev_col_l, ec_r)
                    if bc is not None and prev_ec is not None:
                        tol = _unit_tolerance(unit_scale, prev_ec)
                        cand_diff = bc - prev_ec
                        if abs(cand_diff) > tol:
                            b_bc = _b_val(col_l, bc_r)
                            b_prev_ec = _b_val(prev_col_l, ec_r)
                            base_diff = (b_bc - b_prev_ec) if (b_bc is not None and b_prev_ec is not None) else None
                            b_tol = _unit_tolerance(unit_scale, b_prev_ec) if b_prev_ec is not None else tol
                            bc_parts = [(sh_name, f"{col_l}{bc_r}"), (sh_name, f"{prev_col_l}{ec_r}")]
                            sev = _classify_discrepancy(cand_diff, base_diff, tol, b_tol, participating_cells=bc_parts)
                            suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                            _add_finding(
                                findings, "C12", sev,
                                f"Beginning cash discontinuity at {sh_name}!{col_l}{bc_r}: Beg({bc:.2f}) != Prior End({prev_ec:.2f}){suffix}",
                                sheet=sh_name, cell=f"{col_l}{bc_r}",
                            )

        # Share rollforward (explicit beg/change/end rows per §6.1 C12 & §8.7)
        bs_r = anchors.get("beginning_shares_row")
        es_r = anchors.get("ending_shares_row")
        sc_rows = list(anchors.get("share_change_rows") or [])
        if bs_r is not None and es_r is not None:
            for idx_q, (_, col_l, cinfo) in enumerate(q_ordered):
                bs_v, es_v = _val(col_l, bs_r), _val(col_l, es_r)
                if idx_q > 0:
                    prev_col_l = q_ordered[idx_q - 1][1]
                    prev_es = _val(prev_col_l, es_r)
                    if bs_v is not None and prev_es is not None:
                        s_tol = max(1e-4 * abs(prev_es), 1e-6)
                        cand_diff = bs_v - prev_es
                        if abs(cand_diff) > s_tol and not _has_reconcile_note(_row_note(bs_r)):
                            b_bs_v, b_prev_es = _b_val(col_l, bs_r), _b_val(prev_col_l, es_r)
                            base_diff = (b_bs_v - b_prev_es) if (b_bs_v is not None and b_prev_es is not None) else None
                            b_tol = max(1e-4 * abs(b_prev_es), 1e-6) if b_prev_es is not None else s_tol
                            bs_parts = [(sh_name, f"{col_l}{bs_r}"), (sh_name, f"{prev_col_l}{es_r}")]
                            sev = _classify_discrepancy(cand_diff, base_diff, s_tol, b_tol, participating_cells=bs_parts)
                            suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                            _add_finding(
                                findings, "C12", sev,
                                f"Beginning shares discontinuity at {sh_name}!{col_l}{bs_r}: Beg({bs_v:.2f}) != Prior End({prev_es:.2f}){suffix}",
                                sheet=sh_name, cell=f"{col_l}{bs_r}",
                            )
                if sc_rows and bs_v is not None and es_v is not None:
                    chg_vals = [_val(col_l, r_sc) for r_sc in sc_rows]
                    if all(v is not None for v in chg_vals):
                        chg_sum = sum(float(v) for v in chg_vals if v is not None)
                        s_tol = max(1e-4 * abs(bs_v), 1e-6)
                        cand_diff = (bs_v + chg_sum) - es_v
                        if abs(cand_diff) > s_tol and not _has_reconcile_note(_row_note(es_r)):
                            b_bs_v, b_es_v = _b_val(col_l, bs_r), _b_val(col_l, es_r)
                            b_chg_vals = [_b_val(col_l, r_sc) for r_sc in sc_rows]
                            if b_bs_v is not None and b_es_v is not None and all(v is not None for v in b_chg_vals):
                                base_diff = (b_bs_v + sum(float(v) for v in b_chg_vals if v is not None)) - b_es_v
                                b_tol = max(1e-4 * abs(b_bs_v), 1e-6)
                            else:
                                base_diff = None
                                b_tol = s_tol
                            sr_parts = [(sh_name, f"{col_l}{bs_r}"), (sh_name, f"{col_l}{es_r}")] + [
                                (sh_name, f"{col_l}{r_sc}") for r_sc in sc_rows
                            ]
                            sev = _classify_discrepancy(cand_diff, base_diff, s_tol, b_tol, participating_cells=sr_parts)
                            suffix = " (recalc failed; cached formula value is stale)" if sev == "missing_evidence" else ""
                            _add_finding(
                                findings, "C12", sev,
                                f"Share rollforward broken at {sh_name}!{col_l}{es_r}: Beg({bs_v:.2f}) + Chg({chg_sum:+.2f}) != End({es_v:.2f}){suffix}",
                                sheet=sh_name, cell=f"{col_l}{es_r}",
                            )

    # C13 fullCalcOnLoad, default-template empty-cache guard, exempt cells, baseline error comparison, downstream diffs & new circular references
    recalc_skipped = (recalc_st == "skipped")
    base_full_calc = bool((base_fp.get("calc_properties") or {}).get("full_calc_on_load"))
    cand_full_calc = bool((cand_fp.get("calc_properties") or {}).get("full_calc_on_load"))
    if has_distinct_baseline and not base_full_calc and cand_full_calc:
        if (is_template_build and recalc_failed) or recalc_skipped:
            _add_finding(
                findings, "C13", "missing_evidence",
                (
                    "Recalculation was skipped (--skip-recalc); fullCalcOnLoad=1 enabled so Excel recalculates on open"
                    if recalc_skipped
                    else "Default-template recalculation failed; fullCalcOnLoad=1 enabled so Excel recalculates on open"
                ),
            )
        else:
            _add_finding(
                findings, "C13", "actionable",
                "Workbook <calcPr> has fullCalcOnLoad=1 enabled (was disabled in baseline)",
            )
    elif not has_distinct_baseline and cand_full_calc and ((is_template_build and recalc_failed) or recalc_skipped):
        _add_finding(
            findings, "C13", "missing_evidence",
            (
                "Recalculation was skipped (--skip-recalc); fullCalcOnLoad=1 enabled so Excel recalculates on open"
                if recalc_skipped
                else "Default-template recalculation failed; fullCalcOnLoad=1 enabled so Excel recalculates on open"
            ),
        )
    elif recalc_skipped and not cand_full_calc:
        _add_finding(
            findings, "C13", "actionable",
            "Recalculation was skipped (--skip-recalc) without fullCalcOnLoad=1 enabled; formulas may carry stale or empty cached values",
        )

    # Build exempt cell set strictly from CANDIDATE formulas (Codex R2 #4):
    # never grant exemption to a coordinate whose original CIQ/ext formula was replaced with e.g. =1/0!
    mapped_base_sccs: set[frozenset[str]] = set()
    for scc in base_fp.get("circular_baseline") or []:
        mapped_nodes: set[str] = set()
        for node in scc:
            if "!" in node:
                sh_n, crd = node.rsplit("!", 1)
                nc = model_edit.map_coord_str(cm, sh_n, crd)
                if nc:
                    mapped_nodes.add(f"{sh_n}!{nc.upper()}")
        if mapped_nodes:
            mapped_base_sccs.add(frozenset(mapped_nodes))

    exempt_nodes: set[tuple[str, str]] = set()
    for item in (cand_fp.get("external_links_baseline") or {}).get("cells") or []:
        sh_e = item.get("sheet")
        crd_e = item.get("cell")
        if sh_e and crd_e:
            exempt_nodes.add((str(sh_e), str(crd_e).upper()))
    for sh_name, c_sh in (cand_fp.get("sheets") or {}).items():
        for coord, c_cell in (c_sh.get("cells") or {}).items():
            if c_cell.get("category") == "formula" and c_cell.get("subcategory") in ("plugin", "external_link"):
                exempt_nodes.add((sh_name, coord.upper()))
    for scc in cand_fp.get("circular_baseline") or []:
        scc_set = frozenset(scc)
        if scc_set in mapped_base_sccs or any(scc_set <= b for b in mapped_base_sccs):
            for node in scc:
                if "!" in node:
                    sh_n, crd = node.rsplit("!", 1)
                    exempt_nodes.add((sh_n, crd.upper()))
    exempt_idx = _index_target_coords(exempt_nodes)

    # Build shifted baseline error inventory (Principle #1: pre-existing baseline errors -> baseline_legacy!)
    base_cached_err_nodes: dict[tuple[str, str], str] = {}
    base_ref_formula_nodes: set[tuple[str, str]] = set()
    for sh_name, b_sh in (base_fp.get("sheets") or {}).items():
        for old_coord, b_cell in (b_sh.get("cells") or {}).items():
            if b_cell.get("category") != "formula":
                continue
            nc = model_edit.map_coord_str(cm, sh_name, old_coord)
            if not nc:
                continue
            node = (sh_name, nc.upper())
            if _cell_is_error(b_cell):
                base_cached_err_nodes[node] = str(b_cell.get("cached_value") or "#ERROR!")
            if _formula_has_ref_literal(b_cell.get("formula")):
                base_ref_formula_nodes.add(node)

    # Circular reference diff
    for scc in cand_fp.get("circular_baseline") or []:
        scc_set = frozenset(scc)
        if scc_set in mapped_base_sccs or any(scc_set <= b for b in mapped_base_sccs):
            _add_finding(
                findings, "C13", "baseline_legacy",
                f"Baseline circular reference preserved: {', '.join(scc[:5])}",
            )
        else:
            _add_finding(
                findings, "C13", "actionable",
                f"New circular reference introduced: {', '.join(scc[:5])}",
            )

    # Downstream-of-exempt cache deviations (e.g. =IFERROR(F45, 0) where LO computed 0 while donor kept 38.5)
    for ddiff in (cm.get("recalc_result") or {}).get("downstream_exempt_diffs") or []:
        dsh = str(ddiff.get("sheet") or "")
        dcrd = str(ddiff.get("cell") or "").upper()
        _add_finding(
            findings, "C13", "baseline_legacy",
            f"Downstream-of-exempt cache deviation preserved donor value at {dsh}!{dcrd}: donor={ddiff.get('donor_value')!r} vs recalc={ddiff.get('recalc_value')!r}",
            sheet=dsh, cell=dcrd,
        )

    # Formula errors (cached or recalc_result) + #REF! inside IFERROR
    recalc_errors = (cm.get("recalc_result") or {}).get("errors") or []
    reported_err_nodes: set[tuple[str, str]] = set()
    touched_formula_map: dict[str, set[str]] = {
        str(sh): {str(c).upper() for c in (cs or ())}
        for sh, cs in (cm.get("touched_formula_cells") or {}).items()
    }

    def _classify_error(
        sh: str,
        coord: str,
        err_code: str,
        formula_txt: str,
        *,
        is_ref_in_formula: bool = False,
        kept_donor_cache: bool = False,
        touched_formula: bool | None = None,
    ) -> None:
        cu = coord.upper()
        node = (sh, cu)
        if node in reported_err_nodes:
            return
        reported_err_nodes.add(node)
        is_exempt = (
            (sh not in target_sheets)
            or (node in exempt_nodes)
            or (_reaches_any(node, exempt_nodes, dep_graph, rect_graph, exempt_idx) is not None)
        )
        if is_exempt:
            _add_finding(
                findings, "C13", "baseline_legacy",
                f"Exempt/downstream-of-exempt formula error {err_code} at {sh}!{cu}",
                sheet=sh, cell=cu,
            )
            return
        # Unmodified downstream formula whose baseline non-empty <v> was preserved when LibreOffice errored
        # (e.g. XIRR/XLOOKUP unsupported in LO after driver edit; Prompt R3 #2 / Grok #1)
        is_touched_f = bool(
            touched_formula
            if touched_formula is not None
            else (cu in touched_formula_map.get(sh, set()) or cu in touched_cells.get(sh, set()))
        )
        if kept_donor_cache and not is_touched_f and cu not in touched_cells.get(sh, set()):
            _add_finding(
                findings, "C13", "baseline_legacy",
                f"Unmodified downstream formula LibreOffice error {err_code} at {sh}!{cu} (baseline <v> preserved)",
                sheet=sh, cell=cu,
            )
            return
        is_preexisting = (
            (is_ref_in_formula and node in base_ref_formula_nodes)
            or (not is_ref_in_formula and node in base_cached_err_nodes)
        )
        if is_preexisting and cu not in touched_cells.get(sh, set()):
            _add_finding(
                findings, "C13", "baseline_legacy",
                f"Pre-existing baseline formula error {err_code} at {sh}!{cu}",
                sheet=sh, cell=cu,
            )
            return
        _add_finding(
            findings, "C13", "actionable",
            f"New formula error {err_code} at {sh}!{cu} ({formula_txt[:60]})",
            sheet=sh, cell=cu,
        )

    for re_item in recalc_errors:
        _classify_error(
            str(re_item.get("sheet") or ""),
            str(re_item.get("cell") or ""),
            str(re_item.get("error") or "#ERROR!"),
            str(re_item.get("formula") or ""),
            kept_donor_cache=bool(re_item.get("kept_donor_cache")),
            touched_formula=(
                bool(re_item["touched_formula"])
                if "touched_formula" in re_item and re_item["touched_formula"] is not None
                else None
            ),
        )

    empty_target_formulas: list[tuple[str, str]] = []
    cached_formula_count = 0
    for sh_name, sh_data in (cand_fp.get("sheets") or {}).items():
        if sh_name not in target_sheets:
            continue
        for coord, c_cell in (sh_data.get("cells") or {}).items():
            if c_cell.get("category") != "formula":
                continue
            f_txt = str(c_cell.get("formula") or "")
            cv = c_cell.get("cached_value")
            if cv is not None or c_cell.get("cached_t") is not None:
                cached_formula_count += 1
            if _cell_is_error(c_cell):
                _classify_error(sh_name, coord, str(cv or "#ERROR!"), f_txt)
            elif _formula_has_ref_literal(f_txt):
                _classify_error(sh_name, coord, "#REF! (in formula)", f_txt, is_ref_in_formula=True)
            elif is_template_build and cv is None and c_cell.get("cached_t") is None:
                cu = coord.upper()
                node = (sh_name, cu)
                is_ex = (node in exempt_nodes) or (_reaches_any(node, exempt_nodes, dep_graph, rect_graph, exempt_idx) is not None)
                if not is_ex:
                    empty_target_formulas.append(node)

    if is_template_build and empty_target_formulas:
        sample_empty = ", ".join(f"{s}!{c}" for s, c in empty_target_formulas[:6])
        if recalc_failed:
            if cand_full_calc:
                _add_finding(
                    findings, "C13", "missing_evidence",
                    f"Default-template build has {len(empty_target_formulas)} unrecalculated formula cell(s) after recalc failure ({sample_empty}); fullCalcOnLoad=1 enabled for Excel open recalc",
                )
            else:
                _add_finding(
                    findings, "C13", "actionable",
                    f"Default-template build has {len(empty_target_formulas)} empty formula cell(s) after recalc failure without fullCalcOnLoad=1 enabled ({sample_empty})",
                )
        else:
            _add_finding(
                findings, "C13", "actionable",
                f"Default-template build has {len(empty_target_formulas)} empty formula cell(s) without cached values ({sample_empty}); a successful recalculation is required before delivery",
            )

    # Chart & drawing relationship integrity across ALL sheets (R6 #1):
    # Catch miswired chart data series (e.g. JD chart wired to BABA series), broken drawing/chart rels,
    # or newly cross-shared drawing/chart parts between sheets!
    non_target_set = set(non_target_sheets)
    c14_sheets = (
        [s for s in non_target_sheets if s in cand_order]
        if is_single_company_extract
        else non_target_sheets
    )
    c14_sheet_set = set(c14_sheets)
    all_ops = list(cm.get("ops") or [])
    legal_target_ops = [op for op in all_ops if str(op.get("sheet") or "") not in non_target_set]

    true_base_p: Path | None = None
    if eff_baseline_path is not None and Path(eff_baseline_path).is_file():
        true_base_p = Path(eff_baseline_path).expanduser().resolve()
    elif base_fp.get("source_path") and Path(str(base_fp["source_path"])).is_file():
        true_base_p = Path(str(base_fp["source_path"])).expanduser().resolve()

    expected_nt_xml: dict[str, bytes] = {}
    expected_pkg_payload: dict[str, bytes] = {}
    cand_pkg_payload: dict[str, bytes] = {}
    if true_base_p is not None:
        expected_nt_xml, expected_pkg_payload = _expected_non_target_sheet_xml_map(
            true_base_p, legal_target_ops, c14_sheets
        )
        _, cand_pkg_payload = model_xlsx_hooks._read_package(cand)

        exp_chart_map = model_xlsx_hooks.extract_sheet_chart_bindings(expected_pkg_payload)
        cand_chart_map = model_xlsx_hooks.extract_sheet_chart_bindings(cand_pkg_payload)

        # Check broken drawing/chart refs and chart series formula preservation per sheet
        for sh_name, c_bind in cand_chart_map.items():
            cid = "C14" if sh_name in non_target_set else "C01"
            for brk in c_bind.get("broken_refs") or ():
                _add_finding(
                    findings, cid, "actionable",
                    f"Broken chart/drawing relationship on {sh_name!r}: {brk}",
                    sheet=sh_name,
                )

        for sh_name, e_bind in exp_chart_map.items():
            cid = "C14" if sh_name in non_target_set else "C01"
            c_bind = cand_chart_map.get(sh_name)
            if c_bind is None:
                continue
            exp_series = [ch["formulas"] for ch in (e_bind.get("charts") or ())]
            cand_series = [ch["formulas"] for ch in (c_bind.get("charts") or ())]
            if exp_series:
                if sh_name in non_target_set:
                    if cand_series != exp_series:
                        _add_finding(
                            findings, "C14", "actionable",
                            f"Non-target sheet chart data series mismatch on {sh_name!r}: expected {exp_series!r}, got {cand_series!r}",
                            sheet=sh_name,
                        )
                else:
                    if len(cand_series) < len(exp_series) or cand_series[: len(exp_series)] != exp_series:
                        _add_finding(
                            findings, cid, "actionable",
                            f"Chart data series relationship mismatch on {sh_name!r}: expected {exp_series!r}, got {cand_series!r}",
                            sheet=sh_name,
                        )
            if sh_name in non_target_set:
                e_rels = e_bind.get("rels_bytes")
                c_rels = c_bind.get("rels_bytes")
                if (e_rels is None) != (c_rels is None):
                    _add_finding(
                        findings, "C14", "actionable",
                        f"Non-target sheet relationships file added/removed on {sh_name!r}",
                        sheet=sh_name,
                    )
                elif e_rels is not None and c_rels is not None:
                    if model_xlsx_hooks.canonical_sheet_xml(e_rels) != model_xlsx_hooks.canonical_sheet_xml(c_rels):
                        _add_finding(
                            findings, "C14", "actionable",
                            f"Non-target sheet relationships (.rels) modified on {sh_name!r}",
                            sheet=sh_name,
                        )

        # Detect newly cross-shared drawing or chart parts across distinct sheets
        exp_part_owners: dict[str, set[str]] = defaultdict(set)
        for sh_name, e_bind in exp_chart_map.items():
            for dp in e_bind.get("drawings") or ():
                exp_part_owners[dp].add(sh_name)
            for ch in e_bind.get("charts") or ():
                exp_part_owners[ch["chart_part"]].add(sh_name)
        cand_part_owners: dict[str, set[str]] = defaultdict(set)
        for sh_name, c_bind in cand_chart_map.items():
            for dp in c_bind.get("drawings") or ():
                cand_part_owners[dp].add(sh_name)
            for ch in c_bind.get("charts") or ():
                cand_part_owners[ch["chart_part"]].add(sh_name)
        for part_p, owners in sorted(cand_part_owners.items()):
            if len(owners) > 1 and owners != exp_part_owners.get(part_p, set()):
                ordered_owners = sorted(owners)
                cid = "C14" if any(o in non_target_set for o in ordered_owners) else "C01"
                _add_finding(
                    findings, cid, "actionable",
                    f"Chart/drawing part {part_p!r} is cross-shared across sheets {ordered_owners} (not shared in baseline)",
                    sheet=ordered_owners[0],
                )

    # C14 Multi-company non-target sheets preserved:
    # Independently reject ANY structural op targeting a non-target sheet and compare candidate's
    # FULL normalized worksheet XML directly against TRUE baseline replayed through legal target_ops!
    if is_single_company_extract and dropped_non_target_sheets:
        dropped_preview = ", ".join(dropped_non_target_sheets[:8])
        if len(dropped_non_target_sheets) > 8:
            dropped_preview += f" 等共 {len(dropped_non_target_sheets)} 张"
        _add_finding(
            findings,
            "C14",
            "not_applicable",
            f"从多公司基线拆出单家模型（目标 {tk}）：已移除 {len(dropped_non_target_sheets)} 张非目标公司工作表（{dropped_preview}），保留的 {len(retained_base_sheets)} 张对应工作表照常检查",
            details={
                "extract_single": True,
                "target": tk,
                "dropped_sheets": list(dropped_non_target_sheets),
                "retained_sheets": list(retained_base_sheets),
            },
        )
    if not c14_sheets:
        if not (is_single_company_extract and dropped_non_target_sheets):
            _add_finding(findings, "C14", "not_applicable", "Single-company workbook (no non-target company sheets)")
    else:
        all_base_sheets = [s["name"] for s in (base_fp.get("sheet_order") or [])]
        target_ops: list[dict[str, Any]] = []
        for op in all_ops:
            op_sh = str(op.get("sheet") or "")
            if op_sh in non_target_set:
                _add_finding(
                    findings, "C14", "actionable",
                    f"Illegal structural op {op.get('op')!r} targeted non-target company sheet {op_sh!r}",
                    sheet=op_sh,
                )
            else:
                target_ops.append(op)

        # Full-sheet normalized raw OOXML comparison + per-cell raw XML & SST <si>/<is> verification (R5 #2)
        expected_nt_cells: dict[str, dict[str, Any]] = {}
        cand_nt_xml: dict[str, bytes] = {}
        cand_nt_cells: dict[str, dict[str, Any]] = {}
        base_raw_nt: dict[str, dict[str, dict[str, Any]]] = {}
        cand_raw_nt: dict[str, dict[str, dict[str, Any]]] = {}
        if true_base_p is not None:
            cand_pkg_parts = model_xlsx_hooks._sheet_parts(cand_pkg_payload)
            for nt_sh in c14_sheets:
                c_part = cand_pkg_parts.get(nt_sh)
                if c_part and c_part in cand_pkg_payload:
                    cand_nt_xml[nt_sh] = cand_pkg_payload[c_part]
                if nt_sh in expected_nt_xml:
                    e_root = etree.fromstring(expected_nt_xml[nt_sh], model_xlsx_hooks._XML)
                    expected_nt_cells[nt_sh] = {
                        (c.get("r") or "").upper(): model_xlsx_hooks._canonical_xml(c)
                        for c in e_root.iter(f"{{{model_xlsx_hooks._SML}}}c")
                        if c.get("r")
                    }
                if nt_sh in cand_nt_xml:
                    a_root = etree.fromstring(cand_nt_xml[nt_sh], model_xlsx_hooks._XML)
                    cand_nt_cells[nt_sh] = {
                        (c.get("r") or "").upper(): model_xlsx_hooks._canonical_xml(c)
                        for c in a_root.iter(f"{{{model_xlsx_hooks._SML}}}c")
                        if c.get("r")
                    }
            base_raw_nt = model_xlsx_hooks.extract_raw_xml_cell_states(true_base_p, c14_sheet_set)
            cand_raw_nt = model_xlsx_hooks.extract_raw_xml_cell_states(cand, c14_sheet_set)

        for nt_sh in c14_sheets:
            orig_cells = (base_fp.get("sheets") or {}).get(nt_sh, {}).get("cells") or {}
            act_cells = (cand_fp.get("sheets") or {}).get(nt_sh, {}).get("cells") or {}
            orig_raw = base_raw_nt.get(nt_sh) or {}
            act_raw = cand_raw_nt.get(nt_sh) or {}
            exp_c_map = expected_nt_cells.get(nt_sh) or {}
            act_c_map = cand_nt_cells.get(nt_sh) or {}
            sheet_had_cell_finding = False

            all_coords = sorted(set(orig_cells) | set(act_cells) | set(orig_raw) | set(act_raw) | set(exp_c_map) | set(act_c_map))
            for coord in all_coords:
                oc = orig_cells.get(coord)
                ac = act_cells.get(coord)
                cell_flagged = False
                if oc is not None or ac is not None:
                    if oc is None or ac is None:
                        _add_finding(
                            findings, "C14", "actionable",
                            f"Non-target sheet cell added/removed at {nt_sh}!{coord}",
                            sheet=nt_sh, cell=coord,
                        )
                        sheet_had_cell_finding = True
                        continue
                    if oc.get("category") != ac.get("category"):
                        _add_finding(
                            findings, "C14", "actionable",
                            f"Non-target sheet cell category changed at {nt_sh}!{coord}",
                            sheet=nt_sh, cell=coord,
                        )
                        sheet_had_cell_finding = True
                        continue
                    if oc.get("category") == "formula":
                        orig_f = _norm_formula(oc.get("formula"))
                        expected_f = (
                            _norm_formula(_replay_formula_through_ops(orig_f, nt_sh, all_base_sheets, target_ops))
                            if target_ops
                            else orig_f
                        )
                        act_f = _norm_formula(ac.get("formula"))
                        if act_f != expected_f:
                            _add_finding(
                                findings, "C14", "actionable",
                                f"Non-target sheet formula modified at {nt_sh}!{coord}: expected {expected_f!r}, got {act_f!r}",
                                sheet=nt_sh, cell=coord,
                            )
                            cell_flagged = True
                            sheet_had_cell_finding = True
                        if not _num_close(oc.get("cached_value"), ac.get("cached_value"), rel_tol=1e-9):
                            _add_finding(
                                findings, "C14", "actionable",
                                f"Non-target sheet cached <v> changed/lost at {nt_sh}!{coord}: expected {oc.get('cached_value')!r}, got {ac.get('cached_value')!r}",
                                sheet=nt_sh, cell=coord,
                            )
                            cell_flagged = True
                            sheet_had_cell_finding = True
                    else:
                        if not _num_close(oc.get("cached_value"), ac.get("cached_value"), rel_tol=1e-9):
                            _add_finding(
                                findings, "C14", "actionable",
                                f"Non-target sheet constant modified at {nt_sh}!{coord}: expected {oc.get('cached_value')!r}, got {ac.get('cached_value')!r}",
                                sheet=nt_sh, cell=coord,
                            )
                            cell_flagged = True
                            sheet_had_cell_finding = True

                # Raw OOXML cell-level verification (SST index, rich-text <si>/<is>, explicit t/ph/s attrs, raw <v> text)
                oraw = orig_raw.get(coord)
                araw = act_raw.get(coord)
                if not cell_flagged:
                    xml_diffs: list[str] = []
                    if oraw is not None and araw is not None:
                        if oraw.get("t") != araw.get("t"):
                            xml_diffs.append(f"t={oraw.get('t')!r}->{araw.get('t')!r}")
                        if oraw.get("has_v") != araw.get("has_v") or oraw.get("v_is_empty") != araw.get("v_is_empty"):
                            xml_diffs.append(
                                f"v_state=(has={oraw.get('has_v')},empty={oraw.get('v_is_empty')})->(has={araw.get('has_v')},empty={araw.get('v_is_empty')})"
                            )
                        elif oraw.get("v") != araw.get("v"):
                            xml_diffs.append(f"raw_v={oraw.get('v')!r}->{araw.get('v')!r}")
                        if oraw.get("t") == "s" and araw.get("t") == "s":
                            if oraw.get("v") != araw.get("v"):
                                xml_diffs.append(f"sst_index={oraw.get('v')!r}->{araw.get('v')!r}")
                            if oraw.get("si_c14n") != araw.get("si_c14n"):
                                xml_diffs.append("shared_string <si> rich-text XML changed")
                        elif oraw.get("t") == "inlineStr" and araw.get("t") == "inlineStr":
                            if oraw.get("is_c14n") != araw.get("is_c14n"):
                                xml_diffs.append("inlineStr <is> rich-text XML changed")
                    exp_c_c14n = exp_c_map.get(coord)
                    act_c_c14n = act_c_map.get(coord)
                    if exp_c_c14n is not None or act_c_c14n is not None:
                        if exp_c_c14n != act_c_c14n and not xml_diffs:
                            xml_diffs.append("cell raw XML attributes/content changed")
                    if xml_diffs:
                        _add_finding(
                            findings, "C14", "actionable",
                            f"Non-target sheet raw OOXML cell state changed at {nt_sh}!{coord}: {', '.join(xml_diffs)}",
                            sheet=nt_sh, cell=coord,
                        )
                        sheet_had_cell_finding = True

            # Full-sheet normalized raw XML comparison (catches ignoredErrors, cols, sheetViews, extLst, row attrs, etc.)
            exp_sheet_bytes = expected_nt_xml.get(nt_sh)
            act_sheet_bytes = cand_nt_xml.get(nt_sh)
            if exp_sheet_bytes is not None and act_sheet_bytes is not None:
                if model_xlsx_hooks.canonical_sheet_xml(exp_sheet_bytes) != model_xlsx_hooks.canonical_sheet_xml(act_sheet_bytes):
                    elem_diffs = model_xlsx_hooks.diff_worksheet_xml_summary(exp_sheet_bytes, act_sheet_bytes)
                    non_cell_diffs = [d for d in elem_diffs if d != "sheetData"]
                    if non_cell_diffs or not sheet_had_cell_finding:
                        _add_finding(
                            findings, "C14", "actionable",
                            f"Non-target sheet raw XML modified on {nt_sh!r} (diff elements: {', '.join(elem_diffs or ['worksheet'])})",
                            sheet=nt_sh,
                        )

    # Optional 1-line notice for extLst/x14 or media/drawings (never actionable!)
    if eff_baseline_path is not None and Path(eff_baseline_path).is_file():
        pdiff = model_style.diff_workbook_parts(eff_baseline_path, cand)
        if pdiff.get("has_losses"):
            optional_notices.append(str(pdiff.get("summary") or "Package parts/x14 CF changed"))

    # Surface non-actionable gridcraft open/save warnings (dropped extensions / dataBar CF) recorded during edit
    for gw in cm.get("gridcraft_warnings") or []:
        gw_s = str(gw).strip()
        if gw_s:
            notice = gw_s if gw_s.lower().startswith("gridcraft") else f"gridcraft: {gw_s}"
            if notice not in optional_notices:
                optional_notices.append(notice)

    # P1b: Second independent calculation engine cross-check via gridcraft-cli check --json
    calc_engine = "libreoffice"
    independent_verify = False
    recalc_res_local = cm.get("recalc_result") if isinstance(cm.get("recalc_result"), dict) else {}
    recalc_st_local = str(recalc_res_local.get("status") or "").strip().lower()
    recalc_engine_local = str(recalc_res_local.get("engine") or "").strip().lower()
    is_explicit_new_build = (
        str(mode).strip().lower() == "build"
        or bool(cm.get("explicit_new_build"))
        or (eff_baseline_path is not None and Path(eff_baseline_path).name == "default_model_template.xlsx")
        or (base_fp.get("source_path") is not None and Path(str(base_fp["source_path"])).name == "default_model_template.xlsx")
    )
    has_libreoffice_recalc_success = (
        not recalc_failed
        and recalc_st_local == "success"
        and recalc_engine_local == "libreoffice"
    )
    gc_check = run_gridcraft_check(cand)
    used_strip_fcol_retry = False
    can_retry_strip_fcol = (
        _gc_zero_oracle_check(gc_check)
        and cand_full_calc
        and is_explicit_new_build
        and has_libreoffice_recalc_success
        and cached_formula_count > 0
        and not empty_target_formulas
    )
    if can_retry_strip_fcol:
        gc_retry = run_gridcraft_check(cand, strip_full_calc_on_load=True)
        if gc_retry is not None:
            gc_check = gc_retry
            used_strip_fcol_retry = True
    if gc_check is not None:
        for gw in gc_check.get("warnings") or []:
            gw_s = str(gw).strip()
            if gw_s:
                notice = gw_s if gw_s.lower().startswith("gridcraft") else f"gridcraft: {gw_s}"
                if notice not in optional_notices:
                    optional_notices.append(notice)
        gc_opened = bool(gc_check.get("opened"))
        gc_checked = gc_check.get("checked")
        gc_mismatches = gc_check.get("mismatches") or []
        gc_mismatched_reported = _opt_int(gc_check.get("mismatched"))
        gc_totals_mismatched = (
            _opt_int(gc_check["totals"].get("mismatched"))
            if isinstance(gc_check.get("totals"), dict)
            else None
        )
        gc_reported_mismatched = max(
            (v for v in (gc_mismatched_reported, gc_totals_mismatched) if v is not None),
            default=0,
        )
        gc_mismatches_truncated = gc_opened and gc_reported_mismatched > len(gc_mismatches)
        if gc_mismatches_truncated:
            trunc_notice = (
                f"gridcraft: 第二引擎差异过多，明细被截断"
                f"（报告 {gc_reported_mismatched} 条，实际返回 {len(gc_mismatches)} 条），本次不标双引擎核验"
            )
            if trunc_notice not in optional_notices:
                optional_notices.append(trunc_notice)
        if _gc_zero_oracle_check(gc_check):
            no_val = _opt_int(gc_check.get("no_oracle"))
            fc_val = _opt_int(gc_check.get("formula_cells"))
            detail_part = f"noOracle={no_val}" if no_val is not None else f"formulaCells={fc_val}"
            zero_notice = (
                f"gridcraft: 公式格没有可比对的缓存值（checked=0，{detail_part}），未完成双引擎交叉核验"
            )
            if zero_notice not in optional_notices:
                optional_notices.append(zero_notice)
        gc_verified = (
            gc_opened
            and isinstance(gc_checked, int)
            and not isinstance(gc_checked, bool)
            and gc_checked > 0
            and not gc_mismatches_truncated
        )
        if used_strip_fcol_retry:
            if gc_verified and is_explicit_new_build and has_libreoffice_recalc_success:
                calc_engine = "libreoffice+gridcraft"
                independent_verify = True
        elif gc_verified and not recalc_failed and recalc_st_local not in ("recalc_failed", "incomplete", "skipped"):
            calc_engine = "libreoffice+gridcraft"
            independent_verify = True
        for mm in gc_mismatches if gc_opened else []:
            raw_sh = str(mm.get("sheet") or "").strip()
            raw_cell = str(mm.get("cell") or "").strip()
            if not raw_sh and "!" in raw_cell:
                raw_sh, raw_cell = raw_cell.rsplit("!", 1)
                raw_sh = raw_sh.strip()
                if len(raw_sh) >= 2 and raw_sh[0] == "'" and raw_sh[-1] == "'":
                    raw_sh = raw_sh[1:-1].replace("''", "'")
            cu = raw_cell.replace("$", "").upper()
            if not raw_sh or not cu:
                continue
            exp_val = mm.get("expected")
            act_val = mm.get("actual")
            exp_num = _gc_json_number(exp_val)
            act_num = _gc_json_number(act_val)
            if exp_num is not None and act_num is not None and _num_close(exp_num, act_num, rel_tol=1e-4, abs_tol=1e-4):
                continue
            node = (raw_sh, cu)
            is_ex = (
                (raw_sh not in target_sheets)
                or (node in exempt_nodes)
                or (_reaches_any(node, exempt_nodes, dep_graph, rect_graph, exempt_idx) is not None)
            )
            try:
                mm_col = coordinate_from_string(cu)[0].upper()
            except Exception:
                mm_col = ""
            is_in_scope = (
                cu in touched_cells.get(raw_sh, set())
                or cu in touched_formula_map.get(raw_sh, set())
                or mm_col in {str(c).upper() for c in ((cm.get("added_period_cols") or {}).get(raw_sh) or ())}
            )
            act_err = _gc_error_code(act_val)
            act_is_func_gap = (
                act_err in ("#NAME?", "#VALUE!")
                and exp_num is not None
            )
            if is_ex or not is_in_scope or act_is_func_gap:
                _add_finding(
                    findings,
                    "C13",
                    "baseline_legacy",
                    f"Dual-engine diff (LibreOffice vs gridcraft) at {raw_sh}!{cu}: cached={exp_val!r}, gridcraft={act_val!r}",
                    sheet=raw_sh,
                    cell=cu,
                )
            else:
                _add_finding(
                    findings,
                    "C13",
                    "actionable",
                    f"Dual-engine mismatch (LibreOffice vs gridcraft) at {raw_sh}!{cu}: cached={exp_val!r}, gridcraft={act_val!r}",
                    sheet=raw_sh,
                    cell=cu,
                )

    counts = {
        "actionable": sum(1 for f in findings if f["severity_class"] == "actionable"),
        "baseline_legacy": sum(1 for f in findings if f["severity_class"] == "baseline_legacy"),
        "missing_evidence": sum(1 for f in findings if f["severity_class"] == "missing_evidence"),
        "not_applicable": sum(1 for f in findings if f["severity_class"] == "not_applicable"),
    }

    return {
        "candidate_path": str(cand),
        "candidate_sha256": cand_sha,
        "baseline_path": base_fp.get("source_path"),
        "baseline_sha256": base_sha,
        "readable": True,
        "calc_engine": calc_engine,
        "independent_verify": independent_verify,
        "gridcraft_check": gc_check,
        "is_template_build": is_template_build,
        "empty_formula_count": len(empty_target_formulas),
        "full_calc_on_load": cand_full_calc,
        "extract_single": is_single_company_extract,
        "dropped_sheets": list(dropped_non_target_sheets) if is_single_company_extract else [],
        "findings": findings,
        "counts": counts,
        "optional_notices": optional_notices,
        "dynamic_refs": dynamic_ref_list,
        "missing_required_sheets": missing_required_sheets,
    }


def _render_remaining_issues_md(
    actionable: list[dict[str, Any]],
    failed_stages: list[str],
    candidate_sha256: str | None,
    *,
    audit_possible_mismatches: list[str] | None = None,
    needs_excel_recalc_note: bool = False,
    full_calc_on_load: bool = False,
    recalc_skipped: bool = False,
) -> str:
    lines = [
        "> ⚠️ **模型已按「带问题交付」完成版本登记，以下未决事项或降级阶段供审阅参考：**",
    ]
    for item in actionable:
        loc = f"`{item['sheet']}!{item['cell']}`" if (item.get("sheet") and item.get("cell")) else (
            f"`{item['sheet']}`" if item.get("sheet") else ""
        )
        prefix = f"[{item['check_id']} | 本轮可修未消]"
        lines.append(f"> - `{prefix}` {loc} {item['message']}".strip())
    for pm in list(audit_possible_mismatches or ()):
        pm_s = str(pm or "").strip()
        if pm_s:
            lines.append(f"> - `[历史数字核验 | 待核对 POSSIBLE_MISMATCH]` {pm_s}")
    short_sha = (candidate_sha256 or "unknown")[:12]
    for st in failed_stages:
        lines.append(
            f"> - `[阶段降级记录]` 阶段 `{st}` 执行失败或超时（对应候选模型 SHA-256: `{candidate_sha256 or 'unknown'}` / 前12位 `{short_sha}`）"
        )
    if needs_excel_recalc_note:
        if full_calc_on_load:
            prefix_txt = "本轮跳过复算（`--skip-recalc`）" if recalc_skipped else "复算未完成"
            lines.append(
                f"> - `[公式重算提示]` {prefix_txt}，已开启 `fullCalcOnLoad=1`，公式结果需在 Excel 中打开后重算（对应候选模型 SHA-256: `{candidate_sha256 or 'unknown'}` / 前12位 `{short_sha}`）"
            )
        else:
            lines.append(
                f"> - `[公式重算提示]` 复算未完成，且当前工作簿未开启 `fullCalcOnLoad=1`，公式缓存可能为空或过期，需完成复算或开启 `fullCalcOnLoad=1` 后再交付（对应候选模型 SHA-256: `{candidate_sha256 or 'unknown'}` / 前12位 `{short_sha}`）"
            )
    return "\n".join(lines) + "\n"


def _render_check_md(
    result: dict[str, Any],
    ticker: str,
    failed_stages: list[str],
    *,
    run_id: str | None = None,
) -> str:
    counts = result["counts"]
    indep = bool(result.get("independent_verify", False))
    calc_engine_val = str(result.get("calc_engine") or "libreoffice")
    meta_payload = {
        "candidate_sha256": result.get("candidate_sha256"),
        "baseline_sha256": result.get("baseline_sha256"),
        "run_id": run_id,
        "counts": counts,
        "failed_stages": list(failed_stages),
        "calc_engine": calc_engine_val,
        "independent_verify": indep,
    }
    gc_check_info = result.get("gridcraft_check") if isinstance(result.get("gridcraft_check"), dict) else None
    gc_zero_oracle = _gc_zero_oracle_check(gc_check_info)
    if indep:
        engine_desc = _DUAL_ENGINE_LINE
    elif gc_zero_oracle:
        engine_desc = f"{_SINGLE_ENGINE_LINE}（gridcraft 没有可比对的缓存值，checked=0）"
    else:
        engine_desc = _SINGLE_ENGINE_LINE
    indep_str = "true" if indep else "false"
    gc_count_lines: list[str] = []
    if gc_check_info is not None and gc_check_info.get("opened") and gc_check_info.get("checked") is not None:
        fn_cnt = len(gc_check_info.get("functions") or {})
        fn_part = f"，覆盖函数 `{fn_cnt}` 种" if fn_cnt else ""
        fc_val = gc_check_info.get("formula_cells")
        fc_part = f"`formulaCells={fc_val}` / " if fc_val is not None else ""
        no_val = _opt_int(gc_check_info.get("no_oracle"))
        no_part = f" / `noOracle={no_val}`" if (no_val is not None and no_val > 0) else ""
        zero_part = "（没有可比对的缓存值，未完成双引擎交叉核验）" if gc_zero_oracle else ""
        gc_count_lines.append(
            f"- **gridcraft 核验计数**：{fc_part}`checked={gc_check_info['checked']}` / `matched={gc_check_info.get('matched')}` / `mismatched={gc_check_info.get('mismatched')}`{no_part}{fn_part}{zero_part}"
        )
    base_line = (
        f"- **基线文件**：`{Path(result['baseline_path']).name}`（`sha256: {result.get('baseline_sha256')}`）"
        if (result.get("baseline_path") or result.get("baseline_sha256"))
        else "- **基线文件**：无（全量新模型检查）"
    )
    lines = [
        f"<!-- model-check-meta: {json.dumps(meta_payload, ensure_ascii=False, sort_keys=True)} -->",
        f"# 模型格式与结构检查报告（{ticker.upper()}）",
        "",
        f"- **候选文件**：`{Path(result['candidate_path']).name}`（`sha256: {result['candidate_sha256']}`）",
        base_line,
        *([f"- **运行 ID**：`{run_id}`"] if run_id else []),
        f"- **复算引擎**：`{result.get('calc_engine', 'libreoffice')}`（{engine_desc}；`independent_verify: {indep_str}`）",
        *gc_count_lines,
        "",
        "## 四类问题统计",
        "",
        "| 类别 | 数量 | 说明 |",
        "|---|---:|---|",
        f"| `actionable`（本轮可修） | {counts['actionable']} | 交回建模修改（最多 2 轮） |",
        f"| `baseline_legacy`（基线遗留） | {counts['baseline_legacy']} | 原模型既有项或豁免格下游偏差，不进修改回路 |",
        f"| `missing_evidence`（缺证据） | {counts['missing_evidence']} | 缺锚点、语义冲突或无一致预期源 |",
        f"| `not_applicable`（不适用） | {counts['not_applicable']} | 无法推断子类或单业务无分部等 |",
        "",
    ]
    if failed_stages:
        lines.append(f"- **降级失败阶段**：`{', '.join(failed_stages)}`")
        lines.append("")
    if result["findings"]:
        lines.append("## 检查明细")
        lines.append("")
        for f in result["findings"]:
            loc = f"{f['sheet']}!{f['cell']}" if (f.get("sheet") and f.get("cell")) else (f.get("sheet") or "-")
            lines.append(f"- `[{f['check_id']} | {f['severity_class']}]` `{loc}`: {f['message']}")
        lines.append("")
    if result.get("optional_notices"):
        lines.append("## 可选提示（不产生 actionable）")
        lines.append("")
        for n in result["optional_notices"]:
            lines.append(f"- {n}")
        lines.append("")
    return "\n".join(lines)


def _parse_check_md_meta(check_md_path: Path) -> dict[str, Any] | None:
    """Parse self-recorded ``candidate_sha256`` and 4-class ``counts`` from ``model-check.md``."""
    if not check_md_path.is_file() or check_md_path.stat().st_size == 0:
        return None
    try:
        text = check_md_path.read_text(encoding="utf-8")
    except Exception:
        return None

    # 1. Machine-readable metadata comment written by _render_check_md
    m_meta = re.search(r"<!--\s*model-check-meta:\s*(\{.*?\})\s*-->", text)
    if m_meta:
        try:
            parsed = json.loads(m_meta.group(1))
            if isinstance(parsed, dict) and parsed.get("candidate_sha256"):
                sha = str(parsed["candidate_sha256"]).strip().lower()
                counts = parsed.get("counts") if isinstance(parsed.get("counts"), dict) else None
                out_meta: dict[str, Any] = {
                    "candidate_sha256": sha,
                    "run_id": parsed.get("run_id"),
                    "counts": counts,
                }
                if isinstance(parsed.get("independent_verify"), bool):
                    out_meta["independent_verify"] = parsed["independent_verify"]
                if isinstance(parsed.get("calc_engine"), str) and parsed["calc_engine"].strip():
                    out_meta["calc_engine"] = parsed["calc_engine"].strip()
                return out_meta
        except Exception:
            pass

    # 2. Fallback: parse visible markdown candidate sha256 + 4-class counts table
    m_sha = re.search(r"候选文件[^`\n]*`[^`\n]+`[^`\n]*`sha256:\s*([0-9a-fA-F]{64})`", text)
    if not m_sha:
        m_sha = re.search(r"`sha256:\s*([0-9a-fA-F]{64})`", text)
    if not m_sha:
        return None
    sha = m_sha.group(1).lower()
    m_rid = re.search(r"运行\s*ID[^`\n]*`([^`\n]+)`", text)
    parsed_rid = m_rid.group(1).strip() if m_rid else None
    counts_out: dict[str, int] = {}
    for cls in ("actionable", "baseline_legacy", "missing_evidence", "not_applicable"):
        mc = re.search(rf"\|\s*`{cls}`[^|]*\|\s*(\d+)\s*\|", text)
        if mc:
            counts_out[cls] = int(mc.group(1))
    return {
        "candidate_sha256": sha,
        "run_id": parsed_rid,
        "counts": counts_out if len(counts_out) == 4 else None,
    }


def _render_summary_10lines(
    result: dict[str, Any],
    ticker: str,
    consensus_diff: dict[str, Any] | None = None,
) -> str:
    cand_name = Path(result["candidate_path"]).name
    base_path_val = result.get("baseline_path")
    base_sha8 = str(result.get("baseline_sha256") or "")[:8]
    base_desc = f"`{Path(base_path_val).name}`（`{base_sha8}`）" if base_path_val else "无（全量新模型检查）"
    cand_sha8 = str(result.get("candidate_sha256") or "")[:8]
    lines = [
        f"1. 模型文件：`{cand_name}`（`{cand_sha8}`）",
        f"2. 基线来源：{base_desc}| 本轮可修问题：`{result['counts']['actionable']}`",
    ]
    if consensus_diff and consensus_diff.get("items"):
        lines.append("3. 核心指标 vs 一致预期：")
        for idx, item in enumerate(consensus_diff["items"][:4], start=4):
            h = f"{item['house']:,.2f}" if item.get("house") is not None else "N/A"
            c = f"{item['consensus']:,.2f}"
            dp = f"{item['diff_pct'] * 100:+.1f}%" if item.get("diff_pct") is not None else "N/A"
            lines.append(f"{idx}. {item['period']} {item['metric']}：本方 {h} | 一致预期 {c}（{dp}）")
    elif consensus_diff and consensus_diff.get("empty_reason") == "source_error":
        lines.append("3. 核心指标对比：已运行一致预期比对，但数据来源返回错误（与未跑比对区分）。")
    elif consensus_diff and consensus_diff.get("empty_reason") == "source_empty":
        lines.append("3. 核心指标对比：已运行一致预期比对，但数据来源返回为空（与未跑比对区分）。")
    else:
        lines.append("3. 核心指标对比：本次未附带一致预期差异明细。")
    gc_zero_oracle = _gc_zero_oracle_check(
        result.get("gridcraft_check") if isinstance(result.get("gridcraft_check"), dict) else None
    )
    if result.get("independent_verify"):
        lines.append(f"8. 复算说明：{_DUAL_ENGINE_LINE}（independent_verify=true）。")
    elif gc_zero_oracle:
        lines.append(
            f"8. 复算说明：{_SINGLE_ENGINE_LINE}（LibreOffice；gridcraft 没有可比对的缓存值，checked=0，independent_verify=false）。"
        )
    else:
        lines.append(f"8. 复算说明：{_SINGLE_ENGINE_LINE}（LibreOffice，independent_verify=false）。")
    return "\n".join(lines)


_COORD_SIMPLE_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?(\d+)$")
_CELL_REF_SCAN_RE = re.compile(r"(?:'([^']+)'!|([A-Za-z0-9_.\- ]+)!)?\$?([A-Za-z]{1,3})\$?(\d+)")
_AUDIT_MD_COUNTS_RE = re.compile(
    r"MATCH\s*=\s*`?(\d+)`?\s*\|\s*POSSIBLE_MISMATCH\s*=\s*`?(\d+)`?\s*\|\s*MISSING_EVIDENCE\s*=\s*`?(\d+)`?"
)
_AUDIT_MD_SHA_RE = re.compile(
    r"model_sha256\*{0,2}\s*[：:]\s*`?([0-9a-f]{64})`?",
    re.IGNORECASE,
)
_SHA64_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_META_SHEET_SKIP_TOKENS: tuple[str, ...] = (
    "readme",
    "changelog",
    "change log",
    "consensus",
    "valuation",
    "sotp",
    "checks",
)


def _detect_sheet_historical_columns(
    ws: Any,
    cols_meta: Mapping[str, Any] | None = None,
) -> tuple[int, dict[int, dict[str, Any]], list[str]]:
    """Identify historical actual period columns on worksheet ``ws``.

    Includes:
    - Any non-forecast column whose fingerprint ``cols_meta`` kind is ``annual`` or ``quarter``;
    - Any column whose header ``model_fingerprint.parse_period_header`` recognizes as an actual
      period (including ``annual``, ``quarter``, and ``cumulative`` such as ``6M``/``9M``/``H1``/``1H``/``YTD``).

    Unrecognized non-empty columns in the header row are returned as informational notes in
    ``unrecognized_columns`` and never raise errors.
    """
    best_hdr_row = 1
    best_parsed: dict[int, dict[str, Any]] = {}
    max_r = min(7, int(getattr(ws, "max_row", 0) or 0) + 1)
    max_c = int(getattr(ws, "max_column", 0) or 0) + 1
    for r_h in range(1, max_r):
        found: dict[int, dict[str, Any]] = {}
        for c_h in range(2, max_c):
            raw_h = ws.cell(r_h, c_h).value
            if raw_h is None:
                continue
            p = model_fingerprint.parse_extended_period_header(raw_h)
            if isinstance(p, dict):
                col_l = openpyxl.utils.get_column_letter(c_h).upper()
                found[c_h] = {**p, "col": col_l, "col_idx": c_h}
        if len(found) > len(best_parsed):
            best_parsed = found
            best_hdr_row = r_h

    # Merge any annual/quarter columns recorded in fingerprint cols_meta
    if isinstance(cols_meta, Mapping):
        for col_l, cinfo in cols_meta.items():
            if not isinstance(cinfo, Mapping):
                continue
            if cinfo.get("kind") in ("annual", "quarter", "cumulative"):
                try:
                    c_idx = openpyxl.utils.column_index_from_string(str(col_l).upper())
                except Exception:
                    continue
                if c_idx not in best_parsed:
                    best_parsed[c_idx] = {
                        **dict(cinfo),
                        "col": str(col_l).upper(),
                        "col_idx": c_idx,
                    }

    hist_cols: dict[int, dict[str, Any]] = {
        c_idx: info
        for c_idx, info in best_parsed.items()
        if not bool(info.get("is_forecast"))
    }
    unrecognized: list[str] = []
    if best_parsed:
        min_p = min(best_parsed.keys())
        max_p = max(best_parsed.keys())
        for c_u in range(min_p, max_c):
            if c_u in best_parsed:
                continue
            raw_hdr = ws.cell(best_hdr_row, c_u).value
            if raw_hdr is None or not str(raw_hdr).strip():
                continue
            low_h = str(raw_hdr).strip().lower()
            if c_u > max_p and any(k in low_h for k in ("note", "source", "comment", "备注", "来源", "出处")):
                continue
            col_l = openpyxl.utils.get_column_letter(c_u).upper()
            unrecognized.append(f"{ws.title}!{col_l} ({str(raw_hdr).strip()})")
    return best_hdr_row, hist_cols, unrecognized


def _extract_historical_cell_values(
    workbook_path: Path,
    *,
    ticker: str = "",
) -> dict[str, Any]:
    """Read actual cell values across all historical period columns of ``workbook_path``."""
    if not workbook_path.is_file():
        return {"ok": False, "values": {}, "unrecognized_columns": [], "reason": f"workbook_missing: {workbook_path}"}
    try:
        wb_v = openpyxl.load_workbook(workbook_path, data_only=True)
        wb_f = openpyxl.load_workbook(workbook_path, data_only=False)
    except Exception as exc:
        return {"ok": False, "values": {}, "unrecognized_columns": [], "reason": f"workbook_unreadable: {exc}"}

    try:
        values: dict[tuple[str, int, str], Any] = {}
        unrecognized_all: list[str] = []
        tk_low = str(ticker or "").strip().lower()
        # Compare all non-metadata sheets that have period headers (restrict to target ticker sheets if multi-company)
        candidate_sheets = [
            sname
            for sname in wb_v.sheetnames
            if not any(tok in sname.lower() for tok in _META_SHEET_SKIP_TOKENS)
        ]
        if tk_low:
            ticker_sheets = [
                s for s in candidate_sheets
                if (f"- {tk_low}" in s.lower() or f"_{tk_low}" in s.lower() or s.lower() == tk_low or f"{tk_low} " in s.lower())
            ]
            if ticker_sheets:
                candidate_sheets = ticker_sheets

        for sname in candidate_sheets:
            ws_v = wb_v[sname]
            ws_f = wb_f[sname]
            hdr_row, hist_cols, unrec = _detect_sheet_historical_columns(ws_v)
            unrecognized_all.extend(unrec)
            if not hist_cols:
                continue
            # Build stable per-column period key (period_norm + basis_note + occurrence)
            seen_pkeys: dict[str, int] = {}
            col_pkeys: dict[int, str] = {}
            for c_idx in sorted(hist_cols.keys()):
                info = hist_cols[c_idx]
                base_k = f"{info.get('normalized') or info.get('raw')}|{info.get('basis_note') or ''}"
                occ = seen_pkeys.get(base_k, 0)
                seen_pkeys[base_k] = occ + 1
                col_pkeys[c_idx] = f"{base_k}#{occ}" if occ > 0 else base_k

            for r in range(hdr_row + 1, ws_v.max_row + 1):
                for c_idx, pkey in col_pkeys.items():
                    v = ws_v.cell(r, c_idx).value
                    raw_f = ws_f.cell(r, c_idx).value
                    is_formula = isinstance(raw_f, str) and raw_f.startswith("=")
                    if v is None and raw_f is not None and not is_formula:
                        v = raw_f
                    if v is None and is_formula:
                        # Uncached formula in a historical column: never drop it silently!
                        values[(sname, r, pkey)] = {
                            "value": None,
                            "formula": raw_f.strip(),
                            "uncached_formula": True,
                            "col": hist_cols[c_idx]["col"],
                            "period": str(hist_cols[c_idx].get("normalized") or hist_cols[c_idx].get("raw") or ""),
                        }
                        continue
                    if v is None or (isinstance(v, str) and not v.strip()):
                        continue
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        norm_v: Any = float(v)
                    else:
                        norm_v = str(v).strip()
                    values[(sname, r, pkey)] = {
                        "value": norm_v,
                        "formula": raw_f.strip() if is_formula else None,
                        "uncached_formula": False,
                        "col": hist_cols[c_idx]["col"],
                        "period": str(hist_cols[c_idx].get("normalized") or hist_cols[c_idx].get("raw") or ""),
                    }
        return {
            "ok": True,
            "values": values,
            "unrecognized_columns": unrecognized_all,
            "reason": None,
        }
    finally:
        wb_v.close()
        wb_f.close()


def _cell_values_equal(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        if math.isnan(a) or math.isnan(b):
            return False
        return a == b
    return a == b


def _compare_adjacent_historical_cells(
    prev_path: Path | None,
    cur_path: Path | None,
    *,
    ticker: str = "",
    expected_prev_sha: str | None = None,
    expected_cur_sha: str | None = None,
) -> dict[str, Any]:
    """Directly compare actual cell values across all historical columns between two adjacent candidates.

    Does NOT trust any ledger flags (`reused_from_prior_round`, `historical_touched`, etc.).
    Any added, removed, or modified historical cell value sets ``historical_changed=True``.
    """
    if prev_path is None or not prev_path.is_file():
        return {
            "ok": False,
            "historical_changed": True,
            "changed_cells": ["<prev_candidate_missing>"],
            "unrecognized_columns": [],
            "reason": f"previous candidate missing on disk: {prev_path}",
        }
    if cur_path is None or not cur_path.is_file():
        return {
            "ok": False,
            "historical_changed": True,
            "changed_cells": ["<cur_candidate_missing>"],
            "unrecognized_columns": [],
            "reason": f"current candidate missing on disk: {cur_path}",
        }
    try:
        live_prev_sha = model_fingerprint.file_sha256(prev_path).lower()
        live_cur_sha = model_fingerprint.file_sha256(cur_path).lower()
    except Exception as exc:
        return {
            "ok": False,
            "historical_changed": True,
            "changed_cells": ["<candidate_hash_failed>"],
            "unrecognized_columns": [],
            "reason": f"failed to hash candidate workbooks: {exc}",
        }
    want_prev = str(expected_prev_sha or "").strip().lower()
    if want_prev and live_prev_sha != want_prev:
        return {
            "ok": False,
            "historical_changed": True,
            "changed_cells": ["<prev_candidate_sha_mismatch>"],
            "unrecognized_columns": [],
            "reason": f"previous candidate SHA mismatch: disk={live_prev_sha[:12]} vs expected={want_prev[:12]}",
        }
    want_cur = str(expected_cur_sha or "").strip().lower()
    if want_cur and live_cur_sha != want_cur:
        return {
            "ok": False,
            "historical_changed": True,
            "changed_cells": ["<cur_candidate_sha_mismatch>"],
            "unrecognized_columns": [],
            "reason": f"current candidate SHA mismatch: disk={live_cur_sha[:12]} vs expected={want_cur[:12]}",
        }

    prev_ext = _extract_historical_cell_values(prev_path, ticker=ticker)
    if not prev_ext.get("ok"):
        return {
            "ok": False,
            "historical_changed": True,
            "changed_cells": ["<prev_extract_failed>"],
            "unrecognized_columns": [],
            "reason": str(prev_ext.get("reason") or "prev_extract_failed"),
        }
    cur_ext = _extract_historical_cell_values(cur_path, ticker=ticker)
    if not cur_ext.get("ok"):
        return {
            "ok": False,
            "historical_changed": True,
            "changed_cells": ["<cur_extract_failed>"],
            "unrecognized_columns": [],
            "reason": str(cur_ext.get("reason") or "cur_extract_failed"),
        }

    prev_vals: dict[tuple[str, int, str], dict[str, Any]] = prev_ext["values"]
    cur_vals: dict[tuple[str, int, str], dict[str, Any]] = cur_ext["values"]
    all_keys = sorted(set(prev_vals.keys()) | set(cur_vals.keys()))
    changed: list[str] = []
    for k in all_keys:
        sh, r_idx, pkey = k
        p_ent = prev_vals.get(k)
        c_ent = cur_vals.get(k)
        if p_ent is None and c_ent is not None:
            changed.append(f"{sh}!{c_ent['col']}{r_idx}")
        elif p_ent is not None and c_ent is None:
            changed.append(f"{sh}!{p_ent['col']}{r_idx}")
        elif p_ent is not None and c_ent is not None:
            if p_ent.get("uncached_formula") or c_ent.get("uncached_formula"):
                # Actual value cannot be confirmed without cached result -> require fresh audit evidence
                changed.append(f"{sh}!{c_ent['col']}{r_idx}")
            elif not _cell_values_equal(p_ent["value"], c_ent["value"]):
                changed.append(f"{sh}!{c_ent['col']}{r_idx}")

    unrec = list(dict.fromkeys([*(prev_ext.get("unrecognized_columns") or []), *(cur_ext.get("unrecognized_columns") or [])]))
    return {
        "ok": True,
        "historical_changed": bool(changed),
        "changed_cells": changed,
        "unrecognized_columns": unrec,
        "reason": None,
    }


def _inspect_coord_map_historical_edits(
    candidate_path: Path,
    coord_map_path: Path | None,
    *,
    ticker: str = "",
    expected_candidate_sha: str | None = None,
    coord_map_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fail-closed inspection of whether ``coord_map`` touched any historical actual or derived cell.

    Returns ``{ok, touched_historical, cells, coord_map_sha256, coord_map_bound, reason}``.
    Missing/corrupt coord_map, candidate SHA mismatch, or fingerprint failure all fail closed
    (``ok=False, touched_historical=True``) so callers re-run ``check_model_numbers``.
    """
    if not candidate_path.is_file():
        return {
            "ok": False,
            "touched_historical": True,
            "cells": ["<candidate_missing>"],
            "coord_map_sha256": None,
            "coord_map_bound": False,
            "reason": "candidate_missing",
        }
    try:
        live_cand_sha = model_fingerprint.file_sha256(candidate_path).lower()
    except Exception as exc:
        return {
            "ok": False,
            "touched_historical": True,
            "cells": ["<candidate_unreadable>"],
            "coord_map_sha256": None,
            "coord_map_bound": False,
            "reason": f"candidate_unreadable: {exc}",
        }
    want_sha = str(expected_candidate_sha or "").strip().lower()
    if want_sha and live_cand_sha != want_sha:
        return {
            "ok": False,
            "touched_historical": True,
            "cells": ["<candidate_sha_mismatch>"],
            "coord_map_sha256": None,
            "coord_map_bound": False,
            "reason": f"candidate_sha_mismatch: expected={want_sha[:12]} live={live_cand_sha[:12]}",
        }

    cm_sha: str | None = None
    cm_obj: dict[str, Any] | None = coord_map_doc if isinstance(coord_map_doc, dict) else None
    if coord_map_path is not None:
        if not coord_map_path.is_file():
            return {
                "ok": False,
                "touched_historical": True,
                "cells": ["<coord_map_missing>"],
                "coord_map_sha256": None,
                "coord_map_bound": False,
                "reason": "coord_map_missing",
            }
        try:
            cm_sha = model_fingerprint.file_sha256(coord_map_path).lower()
            parsed = json.loads(coord_map_path.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("coord_map.json root must be a JSON object")
            cm_obj = parsed
        except Exception as exc:
            return {
                "ok": False,
                "touched_historical": True,
                "cells": ["<coord_map_corrupt>"],
                "coord_map_sha256": cm_sha,
                "coord_map_bound": False,
                "reason": f"coord_map_corrupt: {exc}",
            }

    if not isinstance(cm_obj, dict):
        return {
            "ok": False,
            "touched_historical": True,
            "cells": ["<coord_map_missing>"],
            "coord_map_sha256": cm_sha,
            "coord_map_bound": False,
            "reason": "coord_map_missing",
        }

    # Verify candidate SHA binding when coord_map records an output/model SHA
    cm_out_sha = str(
        cm_obj.get("output_sha256")
        or cm_obj.get("candidate_sha256")
        or cm_obj.get("model_sha256")
        or ""
    ).strip().lower()
    if cm_out_sha and cm_out_sha != live_cand_sha:
        return {
            "ok": False,
            "touched_historical": True,
            "cells": ["<coord_map_candidate_mismatch>"],
            "coord_map_sha256": cm_sha,
            "coord_map_bound": False,
            "reason": f"coord_map output_sha256 ({cm_out_sha[:12]}) != candidate ({live_cand_sha[:12]})",
        }
    cm_bound = bool(cm_out_sha and cm_out_sha == live_cand_sha)

    if not isinstance(cm_obj.get("touched_cells"), dict) and not isinstance(cm_obj.get("rollover_actual_cells"), dict):
        return {
            "ok": False,
            "touched_historical": True,
            "cells": ["<coord_map_incomplete>"],
            "coord_map_sha256": cm_sha,
            "coord_map_bound": cm_bound,
            "reason": "coord_map missing touched_cells",
        }

    touched_hist: set[str] = set()
    # Any explicitly registered rollover actual cells/cols are historical by definition
    for sh, cells in (cm_obj.get("rollover_actual_cells") or {}).items():
        if isinstance(cells, list):
            for c in cells:
                cs = str(c).strip().upper()
                if cs:
                    touched_hist.add(f"{sh}!{cs}")
    for sh, cols in (cm_obj.get("rollover_actual_cols") or {}).items():
        if isinstance(cols, list):
            for col in cols:
                cs = str(col).strip().upper()
                if cs:
                    touched_hist.add(f"{sh}!{cs}:*")

    try:
        cand_fp = model_fingerprint.build_fingerprint(candidate_path, ticker=ticker or None)
    except Exception as exc:
        return {
            "ok": False,
            "touched_historical": True,
            "cells": sorted(touched_hist) or ["<fingerprint_failed>"],
            "coord_map_sha256": cm_sha,
            "coord_map_bound": cm_bound,
            "reason": f"fingerprint_failed: {exc}",
        }

    sheets_fp = cand_fp.get("sheets") or {}
    unrecognized_cols: list[str] = []
    # Also load workbook headers so parse_period_header recognizes cumulative actuals (6M/9M/H1/1H/YTD)
    wb_hdr = openpyxl.load_workbook(candidate_path, data_only=True)
    try:
        def _sheet_hist_col_letters(sh_name: str, cols_meta: Mapping[str, Any]) -> set[str]:
            letters: set[str] = {
                str(col_l).upper()
                for col_l, cinfo in cols_meta.items()
                if isinstance(cinfo, dict)
                and cinfo.get("kind") in ("annual", "quarter", "cumulative")
                and not cinfo.get("is_forecast")
            }
            if sh_name in wb_hdr.sheetnames:
                _, hcols, unrec = _detect_sheet_historical_columns(wb_hdr[sh_name], cols_meta)
                letters.update(info["col"] for info in hcols.values())
                unrecognized_cols.extend(unrec)
            return letters

        raw_touched = cm_obj.get("touched_cells") or {}
        if isinstance(raw_touched, dict):
            for sh, cells in raw_touched.items():
                if not isinstance(cells, list) or not cells:
                    continue
                low_sh = str(sh).lower()
                if any(skip in low_sh for skip in _META_SHEET_SKIP_TOKENS):
                    continue
                sh_data = sheets_fp.get(sh)
                if not isinstance(sh_data, dict):
                    return {
                        "ok": False,
                        "touched_historical": True,
                        "cells": sorted(touched_hist) or [f"{sh}!<sheet_unmapped>"],
                        "coord_map_sha256": cm_sha,
                        "coord_map_bound": cm_bound,
                        "reason": f"touched sheet {sh!r} not found in candidate fingerprint",
                    }
                cols_meta = (sh_data.get("period_axis") or {}).get("columns") or {}
                hist_col_letters = _sheet_hist_col_letters(str(sh), cols_meta)
                if not cols_meta and not hist_col_letters:
                    return {
                        "ok": False,
                        "touched_historical": True,
                        "cells": sorted(touched_hist) or [f"{sh}!<period_axis_missing>"],
                        "coord_map_sha256": cm_sha,
                        "coord_map_bound": cm_bound,
                        "reason": f"touched sheet {sh!r} has no detected period columns",
                    }
                for c in cells:
                    cs = str(c).strip().upper()
                    m = _COORD_SIMPLE_RE.match(cs)
                    if not m:
                        touched_hist.add(f"{sh}!{cs}")
                    elif m.group(1).upper() in hist_col_letters:
                        touched_hist.add(f"{sh}!{cs}")

        # Also inspect added_period_cols for any historical period columns
        for sh, cols in (cm_obj.get("added_period_cols") or {}).items():
            if not isinstance(cols, list) or not cols:
                continue
            sh_data = sheets_fp.get(sh)
            cols_meta = ((sh_data or {}).get("period_axis") or {}).get("columns") or {}
            hist_col_letters = _sheet_hist_col_letters(str(sh), cols_meta)
            for col in cols:
                cu = str(col).strip().upper()
                if cu in hist_col_letters:
                    touched_hist.add(f"{sh}!{cu}:*")
    finally:
        wb_hdr.close()

    return {
        "ok": True,
        "touched_historical": bool(touched_hist),
        "cells": sorted(touched_hist),
        "unrecognized_columns": list(dict.fromkeys(unrecognized_cols)),
        "coord_map_sha256": cm_sha,
        "coord_map_bound": cm_bound,
        "reason": None,
    }


def _coord_map_touched_historical_cells(
    candidate_path: Path,
    coord_map: dict[str, Any] | None,
    *,
    ticker: str = "",
) -> list[str]:
    """Return sorted ``Sheet!Cell`` refs where ``coord_map`` touched historical actual or derived-quarter cells."""
    info = _inspect_coord_map_historical_edits(
        candidate_path,
        None,
        ticker=ticker,
        coord_map_doc=coord_map,
    )
    return list(info["cells"])


def _format_audit_possible_mismatch(it: Mapping[str, Any]) -> str:
    """Format a POSSIBLE_MISMATCH audit item with cell, citation, model value, source value, and excerpt."""
    cell_ref = f"`{it.get('sheet')}!{it.get('cell')}`"
    period = str(it.get("period") or "")
    label = str(it.get("label") or "")
    cite = str(it.get("citation_note") or it.get("source") or "未标出处").strip()
    mod_v = it.get("model_value")
    exp_v = it.get("expected_value")
    mod_s = f"{float(mod_v):,.2f}" if isinstance(mod_v, (int, float)) and not isinstance(mod_v, bool) else str(mod_v)
    exp_s = f"{float(exp_v):,.2f}" if isinstance(exp_v, (int, float)) and not isinstance(exp_v, bool) else "N/A"
    quote_s = str(it.get("quote") or "").strip().replace("\n", " ")
    if len(quote_s) > 180:
        quote_s = quote_s[:177] + "..."
    excerpt_part = f" | 原文摘录：{quote_s}" if quote_s else ""
    return f"{cell_ref}（{period} {label}）| 所标出处：{cite} | 模型值：{mod_s} | 原文折算值：{exp_s}{excerpt_part}"


def validate_audit_report_payload(
    adoc: Any,
    am_text: str,
    *,
    expected_sha: str | None = None,
) -> dict[str, Any]:
    """Single shared validator for ``model-audit.json`` + ``model-audit.md``.

    Strictly parses the candidate ``model_sha256`` field (never arbitrary substring),
    recomputes ``MATCH`` / ``POSSIBLE_MISMATCH`` / ``MISSING_EVIDENCE`` counts and
    ``checked_count`` directly from ``items``, and verifies JSON summary, Markdown
    summary, and details agree.
    """
    errors: list[str] = []
    if not isinstance(adoc, dict):
        return {
            "ok": False,
            "errors": ["model-audit.json root must be a JSON object"],
            "model_sha256": None,
            "counts": None,
            "checked_count": 0,
            "possible_mismatch_items": [],
            "missing_evidence_items": [],
            "doc": None,
        }

    a_sha = str(adoc.get("model_sha256") or "").strip().lower()
    if not _SHA64_RE.match(a_sha):
        errors.append(f"model-audit.json missing valid 64-hex model_sha256: {a_sha!r}")
    want_sha = str(expected_sha or "").strip().lower()
    if want_sha and a_sha and a_sha != want_sha:
        errors.append(f"model-audit.json model_sha256 ({a_sha}) != expected ({want_sha})")

    # Strictly parse model_sha256 field in model-audit.md (never arbitrary substring match)
    m_sha = _AUDIT_MD_SHA_RE.search(am_text or "")
    if not m_sha:
        errors.append("model-audit.md missing structured 64-hex model_sha256 field")
    elif a_sha and m_sha.group(1).lower() != a_sha:
        errors.append(
            f"model-audit.md model_sha256 ({m_sha.group(1).lower()}) != model-audit.json ({a_sha})"
        )

    # Recompute counts and checked_count strictly from `items`
    raw_items = adoc.get("items")
    recomputed = {"MATCH": 0, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0}
    possible_mismatch_items: list[str] = []
    missing_items: list[str] = []
    if not isinstance(raw_items, list):
        errors.append("model-audit.json missing 'items' list")
        recomputed_checked = 0
    else:
        recomputed_checked = len(raw_items)
        for idx, it in enumerate(raw_items):
            if not isinstance(it, dict):
                errors.append(f"model-audit.json items[{idx}] must be an object")
                continue
            v = str(it.get("verdict") or "").strip()
            if v not in recomputed:
                errors.append(f"model-audit.json items[{idx}] has invalid verdict {v!r}")
                continue
            recomputed[v] += 1
            if v == "POSSIBLE_MISMATCH":
                possible_mismatch_items.append(_format_audit_possible_mismatch(it))
            elif v == "MISSING_EVIDENCE":
                brief = f"`{it.get('sheet')}!{it.get('cell')}`（{it.get('period')} {it.get('label')}）：{it.get('reason')}"
                missing_items.append(brief)

    a_counts = adoc.get("counts") or {}
    norm_counts: dict[str, int] = {}
    for ck in ("MATCH", "POSSIBLE_MISMATCH", "MISSING_EVIDENCE"):
        v = a_counts.get(ck)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            errors.append(f"model-audit.json missing non-negative integer count {ck!r}")
        else:
            norm_counts[ck] = int(v)

    if isinstance(raw_items, list) and len(norm_counts) == 3:
        for ck in ("MATCH", "POSSIBLE_MISMATCH", "MISSING_EVIDENCE"):
            if norm_counts[ck] != recomputed[ck]:
                errors.append(
                    f"model-audit.json count mismatch for {ck}: summary={norm_counts[ck]} vs recomputed_from_items={recomputed[ck]}"
                )
        raw_checked = adoc.get("checked_count")
        if raw_checked is not None:
            if not isinstance(raw_checked, int) or isinstance(raw_checked, bool) or int(raw_checked) != recomputed_checked:
                errors.append(
                    f"model-audit.json checked_count ({raw_checked!r}) != len(items) ({recomputed_checked})"
                )

    m_cnt = _AUDIT_MD_COUNTS_RE.search(am_text or "")
    if not m_cnt:
        errors.append("model-audit.md missing summary counts line (MATCH / POSSIBLE_MISMATCH / MISSING_EVIDENCE)")
    else:
        md_counts = {
            "MATCH": int(m_cnt.group(1)),
            "POSSIBLE_MISMATCH": int(m_cnt.group(2)),
            "MISSING_EVIDENCE": int(m_cnt.group(3)),
        }
        compare_target = recomputed if isinstance(raw_items, list) else norm_counts
        if len(compare_target) == 3:
            for ck in ("MATCH", "POSSIBLE_MISMATCH", "MISSING_EVIDENCE"):
                if md_counts[ck] != compare_target[ck]:
                    errors.append(
                        f"model-audit.md count mismatch for {ck}: md={md_counts[ck]} vs items={compare_target[ck]}"
                    )

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "model_sha256": a_sha or None,
        "counts": dict(recomputed) if isinstance(raw_items, list) else (norm_counts if len(norm_counts) == 3 else None),
        "checked_count": recomputed_checked,
        "possible_mismatch_items": possible_mismatch_items,
        "missing_evidence_items": missing_items,
        "doc": adoc,
    }


def _validate_audit_report_on_disk(
    dump_dir: Path,
    *,
    expected_sha: str | None = None,
) -> dict[str, Any]:
    """Verify ``model-audit.json`` and ``model-audit.md`` on disk via ``validate_audit_report_payload``."""
    aj_p = dump_dir / "model-audit.json"
    am_p = dump_dir / "model-audit.md"
    if not aj_p.is_file() or aj_p.stat().st_size == 0 or not am_p.is_file() or am_p.stat().st_size == 0:
        return {
            "ok": False,
            "errors": [f"missing non-empty model-audit.json/.md in {dump_dir}"],
            "model_sha256": None,
            "counts": None,
            "checked_count": 0,
            "possible_mismatch_items": [],
            "missing_evidence_items": [],
            "doc": None,
        }
    try:
        adoc = json.loads(aj_p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "ok": False,
            "errors": [f"corrupt model-audit.json: {exc}"],
            "model_sha256": None,
            "counts": None,
            "checked_count": 0,
            "possible_mismatch_items": [],
            "missing_evidence_items": [],
            "doc": None,
        }
    am_text = am_p.read_text(encoding="utf-8")
    return validate_audit_report_payload(adoc, am_text, expected_sha=expected_sha)


def _direct_predecessor_audit_info(
    ledger: Mapping[str, Any] | None,
    *,
    current_round_index: int | None = None,
) -> dict[str, Any]:
    """Return direct predecessor round's verified audit ``evidence_model_sha256`` (never skips rounds)."""
    if not isinstance(ledger, Mapping):
        return {"valid": False, "reason": "ledger_missing"}
    rounds = ledger.get("rounds")
    if not isinstance(rounds, list) or not rounds:
        return {"valid": False, "reason": "rounds_empty"}
    prev_idx = (len(rounds) - 1) if current_round_index is None else (current_round_index - 1)
    if prev_idx < 0 or prev_idx >= len(rounds):
        return {"valid": False, "reason": "no_direct_predecessor"}
    prev = rounds[prev_idx]
    if not isinstance(prev, Mapping):
        return {"valid": False, "reason": "corrupt_predecessor_round"}
    prev_failed = [str(s).strip() for s in (prev.get("failed_stages") or []) if str(s).strip()]
    if "audit" in prev_failed:
        return {"valid": False, "reason": "predecessor_audit_failed"}
    prev_aud = (prev.get("evidence") or {}).get("audit")
    if not isinstance(prev_aud, Mapping):
        return {"valid": False, "reason": "predecessor_missing_audit_evidence"}
    prev_counts = prev_aud.get("counts") or {}
    if not all(
        isinstance(prev_counts.get(ck), int) and not isinstance(prev_counts.get(ck), bool) and int(prev_counts[ck]) >= 0
        for ck in ("MATCH", "POSSIBLE_MISMATCH", "MISSING_EVIDENCE")
    ):
        return {"valid": False, "reason": "predecessor_audit_counts_invalid"}
    prev_ev_sha = str(prev_aud.get("evidence_model_sha256") or "").strip().lower()
    prev_mod_sha = str(prev.get("model_sha256") or "").strip().lower()
    if not _SHA64_RE.match(prev_ev_sha) or not _SHA64_RE.match(prev_mod_sha):
        return {"valid": False, "reason": "predecessor_invalid_sha"}
    return {
        "valid": True,
        "evidence_model_sha256": prev_ev_sha,
        "predecessor_model_sha256": prev_mod_sha,
        "predecessor_candidate_path": str(prev.get("candidate_path") or "").strip() or None,
        "predecessor_index": prev_idx,
    }


def _extract_review_pack_details(
    candidate_path: Path | None,
    ticker: str,
    coord_map: dict[str, Any] | None,
    dynamic_refs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Read touched driver/guidance rows, changelog, dynamic ref deps, and key forecast formulas."""
    details: dict[str, Any] = {
        "drivers_and_guidance": [],
        "changelog_lines": [],
        "dynamic_dep_excerpts": [],
        "key_forecast_formulas": [],
    }
    if candidate_path is None or not candidate_path.is_file():
        return details

    try:
        cand_fp = model_fingerprint.build_fingerprint(candidate_path, ticker=ticker or None)
    except Exception:
        return details

    cm = coord_map if isinstance(coord_map, dict) else {}
    touched_by_sh: dict[str, set[str]] = {}
    for sh, cs in (cm.get("touched_cells") or {}).items():
        if isinstance(cs, list):
            touched_by_sh[str(sh)] = {str(x).strip().upper() for x in cs if str(x).strip()}

    sheets_fp = cand_fp.get("sheets") or {}
    # 1. Touched/added driver assumptions & guidance rows + key forecast formulas
    for sh, sh_data in sheets_fp.items():
        if not isinstance(sh_data, dict):
            continue
        low_sh = sh.lower()
        if any(skip in low_sh for skip in ("readme", "changelog", "change log")):
            continue
        cells_fp = sh_data.get("cells") or {}
        lim = sh_data.get("line_item_map") or {}
        p_axis = sh_data.get("period_axis") or {}
        cols_meta = p_axis.get("columns") or {}
        forecast_cols = [
            col_l
            for col_l, cinfo in cols_meta.items()
            if isinstance(cinfo, dict) and cinfo.get("is_forecast")
        ]
        touched_sh = touched_by_sh.get(sh, set())
        is_guidance_sh = "guidance" in low_sh or "指引" in low_sh
        for coord in sorted(touched_sh)[:40]:
            cmeta = cells_fp.get(coord)
            if not isinstance(cmeta, dict):
                continue
            cat = str(cmeta.get("category") or "")
            if is_guidance_sh or cat in ("driver_input", "guidance_input", "input"):
                m = _COORD_SIMPLE_RE.match(coord)
                r_lbl = ""
                p_lbl = ""
                if m:
                    r_lbl = str((lim.get(m.group(2)) or {}).get("label") or "")
                    p_lbl = str((cols_meta.get(m.group(1)) or {}).get("raw") or m.group(1))
                val_s = cmeta.get("formula") or cmeta.get("cached_value")
                details["drivers_and_guidance"].append(
                    f"`{sh}!{coord}` ({p_lbl} | {r_lbl or cat}): `{val_s}`"
                )

        # Sample key revenue/profit/EPS forecast formulas on target Model sheet
        if low_sh.startswith("model") and forecast_cols:
            anchors = sh_data.get("semantic_anchors") or {}
            sample_cols = forecast_cols[:3]
            for anchor_key, label_zh in (
                ("total_revenue_row", "总收入"),
                ("gross_profit_row", "毛利"),
                ("operating_income_row", "营业利润"),
                ("net_income_row", "净利润"),
                ("eps_row", "每股收益"),
            ):
                r_idx = anchors.get(anchor_key)
                if not r_idx:
                    continue
                row_samples: list[str] = []
                for fc in sample_cols:
                    cmeta = cells_fp.get(f"{fc}{r_idx}")
                    if isinstance(cmeta, dict):
                        p_raw = str((cols_meta.get(fc) or {}).get("raw") or fc)
                        f_txt = cmeta.get("formula")
                        v_txt = cmeta.get("cached_value")
                        row_samples.append(f"{p_raw}: `{f_txt or v_txt}` (值={v_txt})")
                if row_samples:
                    details["key_forecast_formulas"].append(
                        f"- **{sh} 行 {r_idx}（{label_zh}）**：" + "；".join(row_samples)
                    )

    # 2. Extract README & Changelog latest entries directly via openpyxl
    try:
        wb = openpyxl.load_workbook(candidate_path, data_only=True, read_only=True)
        try:
            for sname in wb.sheetnames:
                low = sname.lower()
                if "changelog" in low or "change log" in low or "readme" in low:
                    ws = wb[sname]
                    row_texts: list[str] = []
                    for row in ws.iter_rows(min_row=1, max_row=40, values_only=True):
                        parts = [str(v).strip() for v in row if v is not None and str(v).strip()]
                        if parts:
                            row_texts.append(" | ".join(parts[:6]))
                    details["changelog_lines"] = row_texts[-15:]
                    break
        finally:
            wb.close()
    except Exception:
        pass

    # 3. Dynamic ref upstream & downstream dependency excerpts
    if dynamic_refs:
        # Build reverse dependency index on target sheets
        downstream: dict[tuple[str, str], list[str]] = {}
        for sh, sh_data in sheets_fp.items():
            if not isinstance(sh_data, dict):
                continue
            for coord, cmeta in (sh_data.get("cells") or {}).items():
                f_txt = cmeta.get("formula") if isinstance(cmeta, dict) else None
                if not isinstance(f_txt, str):
                    continue
                for m_ref in _CELL_REF_SCAN_RE.finditer(f_txt):
                    ref_sh = (m_ref.group(1) or m_ref.group(2) or sh).strip()
                    ref_coord = f"{m_ref.group(3).upper()}{m_ref.group(4)}"
                    downstream.setdefault((ref_sh, ref_coord), []).append(f"{sh}!{coord}")

        for d in dynamic_refs[:30]:
            d_sh = str(d.get("sheet") or "")
            d_cell = str(d.get("cell") or "").upper()
            d_form = str(d.get("formula") or "")
            up_refs: list[str] = []
            for m_ref in _CELL_REF_SCAN_RE.finditer(d_form):
                r_sh = (m_ref.group(1) or m_ref.group(2) or d_sh).strip()
                r_coord = f"{m_ref.group(3).upper()}{m_ref.group(4)}"
                r_val = ((sheets_fp.get(r_sh) or {}).get("cells") or {}).get(r_coord, {}).get("cached_value")
                up_refs.append(f"{r_sh}!{r_coord}={r_val!r}")
            down_refs = downstream.get((d_sh, d_cell), [])[:5]
            details["dynamic_dep_excerpts"].append(
                {
                    "sheet": d_sh,
                    "cell": d_cell,
                    "formula": d_form,
                    "upstream": up_refs[:8],
                    "downstream": down_refs,
                }
            )
    return details


def _render_review_pack_md(
    result: dict[str, Any],
    ticker: str,
    summary_10lines: str,
    *,
    candidate_path: Path | None = None,
    coord_map: dict[str, Any] | None = None,
    user_request: str | None = None,
) -> str:
    dyn = result.get("dynamic_refs") or []
    details = _extract_review_pack_details(candidate_path, ticker, coord_map, dyn)
    lines = [
        f"# 模型只读审查摘录（{ticker.upper()}）",
        "",
        f"- **model_sha256**: `{result['candidate_sha256']}`",
        "",
        "## 1. 关键数字变更摘要",
        summary_10lines,
        "",
        "## 2. 本轮新增/修改的驱动假设、管理层指引与变更记录",
    ]
    if details["drivers_and_guidance"]:
        for item in details["drivers_and_guidance"][:30]:
            lines.append(f"- {item}")
    else:
        lines.append("- 本轮未检测到单独标注的驱动假设或指引输入格变更。")
    if details["changelog_lines"]:
        lines.append("")
        lines.append("### 变更记录（README & Changelog）")
        for cl in details["changelog_lines"]:
            lines.append(f"- {cl}")
    unit_notices = [
        str(n).strip()
        for n in (result.get("optional_notices") or [])
        if str(n).strip() and "请核对单位：" in str(n)
    ]
    if unit_notices:
        lines.append("")
        lines.append("### 可选提示（请核对单位）")
        for un in unit_notices[:30]:
            lines.append(f"- {un}")
    lines.extend(
        [
            "",
            "## 3. 动态引用公式（`INDIRECT` / `OFFSET`）及上下游依赖、关键预测行公式抽样",
            "### 动态引用公式与依赖摘录",
        ]
    )
    if not details["dynamic_dep_excerpts"] and not dyn:
        lines.append("- 无动态引用公式。")
    elif details["dynamic_dep_excerpts"]:
        for d in details["dynamic_dep_excerpts"]:
            up_s = ", ".join(d["upstream"]) if d["upstream"] else "无静态解析上游"
            down_s = ", ".join(d["downstream"]) if d["downstream"] else "无直接下游引用"
            lines.append(
                f"- `{d['sheet']}!{d['cell']}`: `{d['formula']}` | 上游：{up_s} | 下游：{down_s}"
            )
    else:
        for d in dyn[:30]:
            lines.append(f"- `{d['sheet']}!{d['cell']}`: `{d['formula']}`")
    lines.append("")
    lines.append("### 关键收入/利润/每股收益预测行公式抽样")
    if details["key_forecast_formulas"]:
        lines.extend(details["key_forecast_formulas"])
    else:
        lines.append("- 未定位到标准预测行锚点。")
    if user_request and str(user_request).strip():
        lines.extend(
            [
                "",
                "## 4. 用户原始要求",
                "<user_verbatim_request>",
                str(user_request).strip(),
                "</user_verbatim_request>",
            ]
        )
    lines.append("")
    return "\n".join(lines)


def _collect_verify_by_sha(existing: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Extract per-candidate-SHA256 verification status from a same-run ledger."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(existing, dict):
        return out
    raw_map = existing.get("independent_verify_by_sha256")
    if isinstance(raw_map, dict):
        for k_sha, v_flag in raw_map.items():
            sha_s = str(k_sha or "").strip().lower()
            if _SHA64_RE.match(sha_s) and isinstance(v_flag, bool):
                out[sha_s] = {
                    "independent_verify": v_flag,
                    "calc_engine": "libreoffice+gridcraft" if v_flag else "libreoffice",
                }
    for rnd in existing.get("rounds") or ():
        if not isinstance(rnd, dict):
            continue
        r_sha = str(rnd.get("model_sha256") or "").strip().lower()
        if not _SHA64_RE.match(r_sha):
            continue
        ev_chk = (rnd.get("evidence") or {}).get("check") if isinstance(rnd.get("evidence"), dict) else None
        r_indep: bool | None = None
        r_eng: str | None = None
        if isinstance(ev_chk, dict) and isinstance(ev_chk.get("independent_verify"), bool):
            r_indep = ev_chk["independent_verify"]
            if isinstance(ev_chk.get("calc_engine"), str) and ev_chk["calc_engine"].strip():
                r_eng = ev_chk["calc_engine"].strip()
        elif isinstance(rnd.get("independent_verify"), bool):
            r_indep = rnd["independent_verify"]
            if isinstance(rnd.get("calc_engine"), str) and rnd["calc_engine"].strip():
                r_eng = rnd["calc_engine"].strip()
        if r_indep is not None:
            out[r_sha] = {
                "independent_verify": r_indep,
                "calc_engine": r_eng or ("libreoffice+gridcraft" if r_indep else "libreoffice"),
            }
    fin_sha = str(existing.get("final_model_sha256") or "").strip().lower()
    if _SHA64_RE.match(fin_sha) and fin_sha not in out and isinstance(existing.get("independent_verify"), bool):
        fin_indep = existing["independent_verify"]
        fin_eng = str(existing.get("calc_engine") or "").strip() or (
            "libreoffice+gridcraft" if fin_indep else "libreoffice"
        )
        out[fin_sha] = {"independent_verify": fin_indep, "calc_engine": fin_eng}
    return out


def _load_existing_ledger(ledger_path: Path) -> dict[str, Any] | None:
    if ledger_path.is_file():
        try:
            return json.loads(ledger_path.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def _rel_or_str(path: Path, workspace: Path) -> str:
    try:
        return path.resolve().relative_to(workspace.resolve()).as_posix()
    except ValueError:
        return str(path)


def _carry_unrecovered_deep_note_failures(
    workflow: str,
    rdir: Path,
    existing: dict[str, Any] | None,
    f_stages: list[str],
) -> list[str]:
    """Preserve still-unrecovered ``mapping`` / ``model_delta`` failures across revision ledgers."""
    eff_wf = str(workflow or (existing or {}).get("workflow") or "").strip()
    if eff_wf != "earnings-deep-update" or not existing:
        return f_stages
    prior_failed: set[str] = set()
    for st in existing.get("failed_stages") or []:
        if isinstance(st, str) and st.strip():
            prior_failed.add(st.strip())
    prior_rounds = existing.get("rounds") or []
    if prior_rounds and isinstance(prior_rounds[-1], dict):
        for st in prior_rounds[-1].get("failed_stages") or []:
            if isinstance(st, str) and st.strip():
                prior_failed.add(st.strip())
    out = list(f_stages)
    for note_stage, fname in (("mapping", "mapping.md"), ("model_delta", "model-delta.md")):
        if note_stage not in prior_failed:
            continue
        np = rdir / fname
        recovered = np.is_file() and np.stat().st_size >= 50
        if not recovered and note_stage not in out:
            out.append(note_stage)
    return out


def _read_progress_run_id(
    research_dir: Path,
    *,
    workflow: str | None = None,
    progress_path: str | Path | None = None,
) -> str | None:
    """Read active workflow ``run_id`` from ``.progress.json`` when present and matching ``workflow``."""
    prog_p = Path(progress_path).expanduser().resolve() if progress_path else (research_dir / ".progress.json")
    if not prog_p.is_file():
        return None
    try:
        doc = json.loads(prog_p.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    rid = str(doc.get("run_id") or "").strip()
    if not rid:
        return None
    prog_wf = str(doc.get("workflow") or "").strip()
    want_wf = str(workflow or "").strip()
    if want_wf and prog_wf and prog_wf != want_wf:
        return None
    return rid


def _resolve_effective_run_id(
    run_id: str | None,
    existing: dict[str, Any] | None,
    research_dir: Path,
    *,
    workflow: str | None = None,
    progress_path: str | Path | None = None,
    manual: bool = False,
) -> str | None:
    """Resolve authoritative ledger ``run_id``: manual (``None``) > explicit > ``.progress.json`` > existing ledger > ``None``."""
    if manual:
        if isinstance(run_id, str) and run_id.strip():
            raise ValueError("cannot combine --manual with a non-empty --run-id")
        return None
    if isinstance(run_id, str) and run_id.strip():
        return run_id.strip()
    prog_rid = _read_progress_run_id(research_dir, workflow=workflow, progress_path=progress_path)
    if prog_rid:
        return prog_rid
    ex_rid = (existing or {}).get("run_id")
    if isinstance(ex_rid, str) and ex_rid.strip():
        return ex_rid.strip()
    return None


def write_check_and_ledger(
    *,
    workspace_dir: str | Path,
    ticker: str,
    research_dir: str | Path,
    candidate_path: str | Path,
    baseline_path: str | Path | None = None,
    fingerprint_path: str | Path | None = None,
    coord_map_path: str | Path | None = None,
    run_id: str | None = None,
    progress_path: str | Path | None = None,
    workflow: str = "company-model",
    mode: str = "update",
    fix_round: int = 0,
    kind: str = "modeling",
    append_revision: bool = False,
    failed_stages: list[str] | None = None,
    manual: bool = False,
    enabled_stages: list[str] | None = None,
    user_request: str | None = None,
    extract_single: bool = False,
) -> dict[str, Any]:
    """Run C01-C14, write ``model_dump/{model-check.md,model-review-pack.md,remaining-issues.md,model-verification.json}``."""
    if manual and isinstance(run_id, str) and run_id.strip():
        raise ValueError("cannot combine --manual with a non-empty --run-id")
    ws = Path(workspace_dir).expanduser().resolve()
    rdir = Path(research_dir).expanduser().resolve()
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)
    cand = Path(candidate_path).expanduser().resolve()

    fp = json.loads(Path(fingerprint_path).read_text(encoding="utf-8")) if fingerprint_path else None
    cm = json.loads(Path(coord_map_path).read_text(encoding="utf-8")) if coord_map_path else None
    cons_json_path = dump_dir / "consensus-diff.json"
    cons_md_path = dump_dir / "consensus-diff.md"
    cons_diff = None
    if cons_json_path.is_file():
        try:
            cons_diff = json.loads(cons_json_path.read_text(encoding="utf-8"))
        except Exception:
            cons_diff = None

    ledger_path = dump_dir / "model-verification.json"
    raw_existing = _load_existing_ledger(ledger_path) if (append_revision or kind == "report_revision") else None
    if manual and raw_existing is not None:
        raw_ex_rid = str(raw_existing.get("run_id") or "").strip() or None
        existing = raw_existing if raw_ex_rid is None else None
    else:
        existing = raw_existing
    existing_mode = str((existing or {}).get("mode") or "").strip().lower()
    req_mode = str(mode or "").strip().lower()
    if req_mode in ("build", "update"):
        eff_mode = req_mode
    elif existing_mode in ("build", "update"):
        eff_mode = existing_mode
    else:
        eff_mode = "update"
    # A full-coverage build run has no user baseline: report revisions must keep
    # full build-mode required-sheet checks instead of silently downgrading to update.
    if (
        str(workflow or "").strip() == "full-coverage"
        and kind == "report_revision"
        and existing_mode == "build"
    ):
        eff_mode = "build"

    res = run_checks(
        candidate_path=cand,
        ticker=ticker,
        baseline_path=baseline_path,
        fingerprint=fp,
        coord_map=cm,
        consensus_diff=cons_diff,
        mode=eff_mode,
        failed_stages=failed_stages,
        workflow=workflow,
        extract_single=extract_single,
    )

    f_stages = [s.strip() for s in (failed_stages or []) if s.strip()]
    recalc_st = str(((cm or {}).get("recalc_result") or {}).get("status") or "").strip().lower()
    if recalc_st in ("recalc_failed", "incomplete", "skipped") and "recalc" not in f_stages:
        f_stages.append("recalc")

    # Principle #4: if consensus-diff.{json,md} was not generated for the current candidate,
    # record "consensus" in failed_stages so the run delivers cleanly as delivered_with_open_issues!
    cons_valid = bool(
        cons_diff is not None
        and cons_md_path.is_file()
        and cons_md_path.stat().st_size > 0
        and res.get("candidate_sha256")
        and str(cons_diff.get("model_sha256") or "").lower() == str(res["candidate_sha256"]).lower()
    )
    if not cons_valid and "consensus" not in f_stages:
        f_stages.append("consensus")

    actionable_list = [f for f in res["findings"] if f["severity_class"] == "actionable"]
    check_md_path = dump_dir / "model-check.md"
    review_pack_path = dump_dir / "model-review-pack.md"
    rem_path = dump_dir / "remaining-issues.md"

    if existing is not None:
        f_stages = _carry_unrecovered_deep_note_failures(workflow, rdir, existing, f_stages)
    eff_run_id = _resolve_effective_run_id(
        run_id, existing, rdir, workflow=workflow, progress_path=progress_path, manual=manual
    )

    check_md_path.write_text(_render_check_md(res, ticker, f_stages, run_id=eff_run_id), encoding="utf-8")
    summary_10 = _render_summary_10lines(res, ticker, cons_diff if cons_valid else None)
    eff_user_req = user_request
    if not eff_user_req:
        req_file = dump_dir / "user-request.txt"
        if req_file.is_file():
            try:
                eff_user_req = req_file.read_text(encoding="utf-8").strip() or None
            except Exception:
                eff_user_req = None
    review_pack_path.write_text(
        _render_review_pack_md(
            res,
            ticker,
            summary_10,
            candidate_path=cand,
            coord_map=cm,
            user_request=eff_user_req,
        ),
        encoding="utf-8",
    )

    has_open = (len(actionable_list) > 0) or (len(f_stages) > 0)
    cand_full_calc_actual = bool(res.get("full_calc_on_load"))
    needs_excel_recalc_note = ("recalc" in f_stages) and bool(
        res.get("is_template_build")
        or int(res.get("empty_formula_count") or 0) > 0
        or cand_full_calc_actual
        or recalc_st == "skipped"
    )
    if not res["readable"]:
        final_status = "failed_unusable"
    elif has_open:
        final_status = "delivered_with_open_issues"
        rem_path.write_text(
            _render_remaining_issues_md(
                actionable_list,
                f_stages,
                res["candidate_sha256"],
                needs_excel_recalc_note=needs_excel_recalc_note,
                full_calc_on_load=cand_full_calc_actual,
                recalc_skipped=(recalc_st == "skipped"),
            ),
            encoding="utf-8",
        )
    else:
        final_status = "pass"
        if rem_path.exists():
            rem_path.unlink()

    rounds = list((existing or {}).get("rounds") or [])
    prev_fix_rounds = int((existing or {}).get("fix_rounds") or 0)
    eff_fix_rounds = prev_fix_rounds if kind == "report_revision" else max(prev_fix_rounds, int(fix_round))

    cur_calc_engine = str(res.get("calc_engine") or "libreoffice")
    cur_independent_verify = bool(res.get("independent_verify", False))
    evidence: dict[str, Any] = {
        "check": {
            "path": _rel_or_str(check_md_path, ws),
            "evidence_model_sha256": res["candidate_sha256"],
            "counts": res["counts"],
            "calc_engine": cur_calc_engine,
            "independent_verify": cur_independent_verify,
        }
    }
    if cons_valid and cons_diff is not None:
        evidence["consensus"] = {
            "path": _rel_or_str(cons_json_path, ws),
            "md_path": _rel_or_str(cons_md_path, ws),
            "evidence_model_sha256": cons_diff.get("model_sha256"),
            "status": cons_diff.get("status"),
            "exceeds_count": cons_diff.get("exceeds_count", 0),
            "missing_rationale_count": cons_diff.get("missing_rationale_count", 0),
        }

    round_entry = {
        "round_index": len(rounds) + 1,
        "kind": kind,
        "run_id": eff_run_id,
        "candidate_path": _rel_or_str(cand, ws),
        "model_sha256": res["candidate_sha256"],
        "calc_engine": cur_calc_engine,
        "independent_verify": cur_independent_verify,
        "failed_stages": f_stages,
        "counts": res["counts"],
        "evidence": evidence,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    rounds.append(round_entry)

    verify_by_sha = _collect_verify_by_sha(existing)
    if res.get("candidate_sha256"):
        verify_by_sha[str(res["candidate_sha256"]).lower()] = {
            "independent_verify": cur_independent_verify,
            "calc_engine": cur_calc_engine,
        }

    raw_en_stages = (
        enabled_stages
        if enabled_stages is not None
        else ((existing or {}).get("enabled_stages") or [])
    )
    eff_enabled = list(dict.fromkeys(["check", "consensus", *raw_en_stages]))
    ledger = {
        "schema_version": 2,
        "workflow": workflow,
        "mode": eff_mode,
        "ticker": ticker.strip().upper(),
        "run_id": eff_run_id,
        "baseline_path": _rel_or_str(Path(res["baseline_path"]), ws) if res.get("baseline_path") else None,
        "baseline_sha256": res.get("baseline_sha256"),
        "calc_engine": cur_calc_engine,
        "independent_verify": cur_independent_verify,
        "independent_verify_by_sha256": {
            sha_k: bool(v["independent_verify"]) for sha_k, v in sorted(verify_by_sha.items())
        },
        "enabled_stages": eff_enabled,
        "fix_rounds": eff_fix_rounds,
        "failed_stages": f_stages,
        "missing_required_sheets": list(res.get("missing_required_sheets") or []),
        "rounds": rounds,
        "final_status": final_status,
        "final_model_path": _rel_or_str(cand, ws) if res["readable"] else None,
        "final_model_sha256": res["candidate_sha256"] if res["readable"] else None,
        "remaining_issues_path": _rel_or_str(rem_path, ws) if has_open else None,
        "summary_10lines": summary_10,
    }
    ledger_path.write_text(json.dumps(ledger, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        **res,
        "final_status": final_status,
        "failed_stages": f_stages,
        "ledger_path": str(ledger_path),
        "check_md_path": str(check_md_path),
        "review_pack_path": str(review_pack_path),
        "remaining_issues_path": str(rem_path) if has_open else None,
        "summary_10lines": summary_10,
        "ledger": ledger,
    }


def update_p1_ledger(
    *,
    workspace_dir: str | Path,
    ticker: str,
    research_dir: str | Path,
    candidate_path: str | Path,
    enabled_stages: list[str] | None = None,
    audit_failed: bool = False,
    audit_reused_sha: str | None = None,
    review_result: dict[str, Any] | None = None,
    review_failed: bool = False,
    review_mode: str | None = None,
    review_note: str | None = None,
    modeling_model: str | None = None,
    reviewer_model: str | None = None,
    review_attached_files: list[dict[str, Any]] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Attach P1 Stage 4 (hint-only audit) and Stage 5 (review) evidence or failure records to ``model-verification.json``."""
    ws = Path(workspace_dir).expanduser().resolve()
    rdir = Path(research_dir).expanduser().resolve()
    dump_dir = rdir / "model_dump"
    ledger_path = dump_dir / "model-verification.json"
    rem_path = dump_dir / "remaining-issues.md"
    cand = Path(candidate_path).expanduser().resolve()

    ledger = _load_existing_ledger(ledger_path)
    if not isinstance(ledger, dict):
        raise ValueError(f"missing or corrupt ledger: {ledger_path}")
    rounds = list(ledger.get("rounds") or [])
    if not rounds:
        raise ValueError("ledger rounds[] is empty")

    cand_sha = model_fingerprint.file_sha256(cand) if cand.is_file() else str(ledger.get("final_model_sha256") or "")
    last_round = dict(rounds[-1])
    evidence = dict(last_round.get("evidence") or {})
    f_stages = [
        str(s).strip()
        for s in (last_round.get("failed_stages") or [])
        if str(s).strip() and str(s).strip() != "p1_ledger"
    ]

    eff_enabled = list(
        dict.fromkeys(
            [
                "check",
                "consensus",
                *(enabled_stages or ledger.get("enabled_stages") or ["audit", "review"]),
            ]
        )
    )

    p1_open_findings: list[dict[str, Any]] = []
    audit_possible_mismatch_items: list[str] = []

    # --- Stage 4: hint-only audit (never adds actionable / never triggers fix loop) ---
    audit_report_info: dict[str, Any] | None = None
    if "audit" in eff_enabled:
        audit_json_p = dump_dir / "model-audit.json"
        audit_md_p = dump_dir / "model-audit.md"
        if audit_failed:
            if "audit" not in f_stages:
                f_stages.append("audit")
            evidence.pop("audit", None)
        elif audit_reused_sha:
            # Direct adjacent-round report_revision audit reuse (never trusts ledger flags):
            # 1) Direct predecessor round (rounds[-2]) must hold valid audit evidence;
            # 2) Directly compare historical column cell values between predecessor candidate and
            #    current candidate on disk (zero historical changes required);
            # 3) Disk model-audit.json/.md must validate (including recomputed 3-state counts).
            pred = _direct_predecessor_audit_info(ledger, current_round_index=len(rounds) - 1)
            want_reuse_sha = str(audit_reused_sha).strip().lower()
            prev_cand_p = (
                _resolve_ws_path(ws, pred.get("predecessor_candidate_path"))
                if pred.get("valid")
                else None
            )
            hist_cmp = (
                _compare_adjacent_historical_cells(
                    prev_cand_p,
                    cand,
                    ticker=ticker,
                    expected_prev_sha=pred.get("predecessor_model_sha256"),
                    expected_cur_sha=cand_sha,
                )
                if pred.get("valid")
                else {"ok": False, "historical_changed": True, "changed_cells": [], "reason": str(pred.get("reason") or "invalid_predecessor")}
            )
            disk_aud = (
                _validate_audit_report_on_disk(dump_dir, expected_sha=pred["evidence_model_sha256"])
                if pred.get("valid")
                else {"ok": False, "errors": [str(pred.get("reason") or "invalid_predecessor")]}
            )
            reuse_valid = (
                bool(pred.get("valid"))
                and pred.get("evidence_model_sha256") == want_reuse_sha
                and str(last_round.get("kind") or "") == "report_revision"
                and bool(hist_cmp.get("ok"))
                and not bool(hist_cmp.get("historical_changed"))
                and bool(disk_aud.get("ok"))
                and disk_aud.get("counts") is not None
            )
            if reuse_valid:
                audit_report_info = disk_aud
                audit_possible_mismatch_items = list(disk_aud.get("possible_mismatch_items") or [])
                evidence["audit"] = {
                    "path": _rel_or_str(audit_json_p, ws),
                    "md_path": _rel_or_str(audit_md_p, ws),
                    "evidence_model_sha256": pred["evidence_model_sha256"],
                    "predecessor_model_sha256": pred["predecessor_model_sha256"],
                    "counts": dict(disk_aud["counts"]),
                    "hint_only": True,
                }
                if "audit" in f_stages:
                    f_stages.remove("audit")
            else:
                if "audit" not in f_stages:
                    f_stages.append("audit")
                evidence.pop("audit", None)
        else:
            disk_aud = _validate_audit_report_on_disk(dump_dir, expected_sha=cand_sha)
            if disk_aud.get("ok") and disk_aud.get("counts") is not None:
                audit_report_info = disk_aud
                norm_counts = dict(disk_aud["counts"])
                audit_possible_mismatch_items = list(disk_aud.get("possible_mismatch_items") or [])
                evidence["audit"] = {
                    "path": _rel_or_str(audit_json_p, ws),
                    "md_path": _rel_or_str(audit_md_p, ws),
                    "evidence_model_sha256": str(disk_aud["model_sha256"]),
                    "counts": norm_counts,
                    "hint_only": True,
                }
                if "audit" in f_stages:
                    f_stages.remove("audit")
            else:
                if "audit" not in f_stages:
                    f_stages.append("audit")
                evidence.pop("audit", None)

    # --- Stage 5: review ---
    eff_review_mode = review_mode or ledger.get("review_mode")
    eff_review_note = review_note if review_note is not None else ledger.get("review_note")
    if eff_review_mode == "same_family_fallback" and not (eff_review_note and "未能异族审查" in str(eff_review_note)):
        eff_review_note = "未能异族审查（当前仅单一模型家族可用，已按同家族回退执行）"

    if "review" in eff_enabled:
        review_pack_p = dump_dir / "model-review-pack.md"
        if review_failed or not isinstance(review_result, dict):
            if "review" not in f_stages:
                f_stages.append("review")
            evidence.pop("review", None)
        else:
            verdict = str(review_result.get("verdict") or "").strip().lower()
            must_fix = [str(x).strip() for x in (review_result.get("must_fix") or []) if str(x).strip()]
            notes = [str(x).strip() for x in (review_result.get("notes") or []) if str(x).strip()]
            if verdict not in ("pass", "revise"):
                if "review" not in f_stages:
                    f_stages.append("review")
                evidence.pop("review", None)
            else:
                if must_fix and verdict == "pass":
                    verdict = "revise"
                rp_file_sha: str | None = None
                if review_pack_p.is_file() and review_pack_p.stat().st_size > 0:
                    rp_file_sha = hashlib.sha256(review_pack_p.read_bytes()).hexdigest()
                rev_ev: dict[str, Any] = {
                    "review_pack_path": _rel_or_str(review_pack_p, ws) if review_pack_p.is_file() else None,
                    "review_pack_sha256": rp_file_sha,
                    "evidence_model_sha256": cand_sha,
                    "verdict": verdict,
                    "summary": str(review_result.get("summary") or "").strip(),
                    "must_fix_count": len(must_fix),
                    "must_fix": must_fix,
                    "notes_count": len(notes),
                    "notes": notes,
                    "review_mode": eff_review_mode,
                    "modeling_model": modeling_model,
                    "reviewer_model": reviewer_model,
                    "review_note": eff_review_note,
                }
                if isinstance(review_attached_files, list) and review_attached_files:
                    rev_ev["attached_files"] = list(review_attached_files)
                    for att in review_attached_files:
                        if (
                            isinstance(att, dict)
                            and Path(str(att.get("path") or "")).name.lower() == "model-review-pack.md"
                        ):
                            inj_sha = str(att.get("injected_sha256") or "").strip().lower()
                            if att.get("exists") and _SHA64_RE.match(inj_sha):
                                rev_ev["injected_review_pack_sha256"] = inj_sha
                            break
                evidence["review"] = rev_ev
                if "review" in f_stages:
                    f_stages.remove("review")
                for mf in must_fix:
                    _add_finding(p1_open_findings, "REVIEW", "actionable", mf)

    # Determine whether any check actionable issues, review must_fix, failed stages,
    # or hint-only POSSIBLE_MISMATCH items need to be surfaced in remaining-issues.md.
    chk_counts = (evidence.get("check") or {}).get("counts") or last_round.get("counts") or {}
    chk_actionable = int(chk_counts.get("actionable", 0)) if isinstance(chk_counts, dict) else 0
    has_open = (
        (chk_actionable > 0)
        or (len(p1_open_findings) > 0)
        or (len(f_stages) > 0)
        or (len(audit_possible_mismatch_items) > 0)
    )

    if ledger.get("final_status") == "failed_unusable":
        final_status = "failed_unusable"
    elif has_open:
        final_status = "delivered_with_open_issues"
        existing_rem_lines: list[str] = []
        if rem_path.is_file():
            for ln in rem_path.read_text(encoding="utf-8").splitlines():
                if (
                    ln.startswith("> - ")
                    and "[阶段降级记录]" not in ln
                    and "[AUDIT" not in ln
                    and "[历史数字核验" not in ln
                    and "[REVIEW" not in ln
                ):
                    existing_rem_lines.append(ln)
        rem_text = _render_remaining_issues_md(
            p1_open_findings,
            f_stages,
            cand_sha,
            audit_possible_mismatches=audit_possible_mismatch_items,
        )
        if existing_rem_lines:
            rem_text = rem_text.rstrip() + "\n" + "\n".join(existing_rem_lines) + "\n"
        rem_path.write_text(rem_text, encoding="utf-8")
    else:
        final_status = "pass"
        if rem_path.exists():
            rem_path.unlink()

    last_round["failed_stages"] = f_stages
    last_round["evidence"] = evidence
    if run_id and not last_round.get("run_id"):
        last_round["run_id"] = run_id
    rounds[-1] = last_round

    ledger["enabled_stages"] = eff_enabled
    ledger["failed_stages"] = f_stages
    ledger["rounds"] = rounds
    ledger["final_status"] = final_status
    ledger["remaining_issues_path"] = _rel_or_str(rem_path, ws) if has_open else None
    if eff_review_mode:
        ledger["review_mode"] = eff_review_mode
    if eff_review_note:
        ledger["review_note"] = eff_review_note
    if modeling_model:
        ledger["modeling_model"] = modeling_model
    if reviewer_model:
        ledger["reviewer_model"] = reviewer_model
    if run_id and not ledger.get("run_id"):
        ledger["run_id"] = run_id

    ledger_path.write_text(json.dumps(ledger, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "status": "ok",
        "final_status": final_status,
        "enabled_stages": eff_enabled,
        "failed_stages": f_stages,
        "p1_actionable_count": len(p1_open_findings),
        "p1_actionable_issues": [f["message"] for f in p1_open_findings],
        "audit_counts": (audit_report_info or {}).get("counts"),
        "audit_model_sha256": (audit_report_info or {}).get("model_sha256"),
        "audit_possible_mismatch_items": list(audit_possible_mismatch_items),
        "audit_missing_evidence_items": list((audit_report_info or {}).get("missing_evidence_items") or []),
        "review_mode": eff_review_mode,
        "review_note": eff_review_note,
        "modeling_model": modeling_model or ledger.get("modeling_model"),
        "reviewer_model": reviewer_model or ledger.get("reviewer_model"),
        "ledger_path": str(ledger_path),
        "remaining_issues_path": str(rem_path) if has_open else None,
        "ledger": ledger,
    }


def write_fallback_ledger(
    *,
    workspace_dir: str | Path,
    ticker: str,
    research_dir: str | Path,
    candidate_path: str | Path,
    kind: str = "modeling",
    failed_stages: list[str] | None = None,
    run_id: str | None = None,
    progress_path: str | Path | None = None,
    workflow: str = "company-model",
    mode: str | None = None,
    baseline_path: str | Path | None = None,
    fix_rounds: int | None = None,
    reason: str | None = None,
    manual: bool = False,
    enabled_stages: list[str] | None = None,
    review_result: dict[str, Any] | None = None,
    review_mode: str | None = None,
    review_note: str | None = None,
    modeling_model: str | None = None,
    reviewer_model: str | None = None,
    review_attached_files: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Write ``model-verification.json`` & ``remaining-issues.md`` when stage reports were never created (§3.2)."""
    if manual and isinstance(run_id, str) and run_id.strip():
        raise ValueError("cannot combine --manual with a non-empty --run-id")
    ws = Path(workspace_dir).expanduser().resolve()
    rdir = Path(research_dir).expanduser().resolve()
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)
    cand = Path(candidate_path).expanduser().resolve()

    ok_read, read_msg = model_readable.check_workbook_readable(cand)
    cand_sha = model_fingerprint.file_sha256(cand) if cand.is_file() else None
    base_p = Path(baseline_path).expanduser().resolve() if baseline_path else None
    base_sha = model_fingerprint.file_sha256(base_p) if (base_p and base_p.is_file()) else None
    if base_sha and cand_sha and base_sha.lower() == cand_sha.lower():
        base_p = None
        base_sha = None

    f_stages = [s.strip() for s in (failed_stages or []) if s.strip()]
    if not f_stages:
        f_stages = ["check"]

    ledger_path = dump_dir / "model-verification.json"
    rem_path = dump_dir / "remaining-issues.md"
    raw_existing = _load_existing_ledger(ledger_path)
    eff_workflow = workflow or (raw_existing or {}).get("workflow") or "company-model"
    # Resolve effective run_id FIRST (manual=None > explicit > .progress.json > existing ledger),
    # and only carry forward prior ledger state/rounds when the existing ledger belongs to THIS run
    # (or is also a pure-manual ledger when manual=True).
    eff_run_id = _resolve_effective_run_id(
        run_id, raw_existing, rdir, workflow=eff_workflow, progress_path=progress_path, manual=manual
    )
    existing_rid = str((raw_existing or {}).get("run_id") or "").strip() or None
    existing = (
        raw_existing
        if (
            raw_existing is not None
            and (
                (manual and existing_rid is None)
                or (not manual and (not eff_run_id or not existing_rid or existing_rid == eff_run_id))
            )
        )
        else None
    )
    existing_mode = str((existing or {}).get("mode") or "").strip().lower()
    eff_mode = str(mode or existing_mode or "").strip().lower()
    if eff_mode not in ("build", "update"):
        eff_mode = "build" if not (base_p or (existing or {}).get("baseline_path")) else "update"
    if (
        eff_workflow == "full-coverage"
        and kind == "report_revision"
        and existing_mode == "build"
    ):
        eff_mode = "build"
    f_stages = _carry_unrecovered_deep_note_failures(eff_workflow, rdir, existing, f_stages)

    missing_required_sheets: list[str] = []
    if eff_workflow == "full-coverage" and ok_read:
        ok_sh, sheet_names, _sh_err = _read_workbook_sheet_names(cand)
        if ok_sh:
            missing_required_sheets = _missing_full_coverage_sheets(sheet_names, eff_mode)

    rounds = list((existing or {}).get("rounds") or [])
    prev_fix = int((existing or {}).get("fix_rounds") or 0)
    eff_fix = prev_fix if kind == "report_revision" else (int(fix_rounds) if fix_rounds is not None else prev_fix)

    evidence: dict[str, Any] = {}
    cons_json = dump_dir / "consensus-diff.json"
    cons_md = dump_dir / "consensus-diff.md"
    cons_matched = False
    if "consensus" not in f_stages and cons_json.is_file() and cons_md.is_file() and cons_md.stat().st_size > 0:
        try:
            cd = json.loads(cons_json.read_text(encoding="utf-8"))
            if cand_sha and str(cd.get("model_sha256") or "").lower() == cand_sha.lower():
                evidence["consensus"] = {
                    "path": _rel_or_str(cons_json, ws),
                    "md_path": _rel_or_str(cons_md, ws),
                    "evidence_model_sha256": cd.get("model_sha256"),
                    "status": cd.get("status"),
                }
                cons_matched = True
        except Exception:
            pass
    if "consensus" not in f_stages and not cons_matched:
        f_stages.append("consensus")

    # Never blindly label a stale or cross-run model-check.md as current-run evidence (Codex R2 #8)!
    check_md = dump_dir / "model-check.md"
    check_matched = False
    parsed_check_counts: dict[str, Any] | None = None
    parsed_check_meta_matched: dict[str, Any] | None = None
    _four_keys = ("actionable", "baseline_legacy", "missing_evidence", "not_applicable")
    if "check" not in f_stages and check_md.is_file() and check_md.stat().st_size > 0:
        parsed_meta = _parse_check_md_meta(check_md)
        if parsed_meta and cand_sha and str(parsed_meta.get("candidate_sha256") or "").lower() == cand_sha.lower():
            rpt_rid = parsed_meta.get("run_id")
            rid_ok = (rpt_rid is None) if manual else ((not eff_run_id) or (rpt_rid == eff_run_id))
            rpt_cnts = parsed_meta.get("counts")
            cnts_ok = isinstance(rpt_cnts, dict) and all(
                k in rpt_cnts and isinstance(rpt_cnts[k], int) for k in _four_keys
            )
            if rid_ok and cnts_ok:
                parsed_check_counts = {k: int(rpt_cnts[k]) for k in _four_keys}
                parsed_check_meta_matched = parsed_meta
                evidence["check"] = {
                    "path": _rel_or_str(check_md, ws),
                    "evidence_model_sha256": parsed_meta["candidate_sha256"],
                    "run_id": rpt_rid,
                    "counts": parsed_check_counts,
                }
                check_matched = True
    if "check" not in f_stages and not check_matched:
        f_stages.append("check")

    raw_fb_en = (
        enabled_stages
        if enabled_stages is not None
        else ((existing or {}).get("enabled_stages") or [])
    )
    eff_enabled = list(dict.fromkeys(["check", "consensus", *raw_fb_en]))
    prior_last_round = (
        existing.get("rounds")[-1]
        if isinstance(existing, dict)
        and isinstance(existing.get("rounds"), list)
        and existing.get("rounds")
        and isinstance(existing.get("rounds")[-1], dict)
        else {}
    )
    prior_ev = prior_last_round.get("evidence") if isinstance(prior_last_round.get("evidence"), dict) else {}
    prior_round_sha = str(prior_last_round.get("model_sha256") or "").strip().lower()
    if cand_sha and prior_round_sha == cand_sha.lower():
        for ps in prior_last_round.get("failed_stages") or []:
            ps_s = str(ps).strip()
            if ps_s and ps_s not in ("audit", "review", "check", "consensus", "p1_ledger") and ps_s not in f_stages:
                f_stages.append(ps_s)
    audit_possible_mismatch_items: list[str] = []

    if "audit" in eff_enabled and "audit" not in f_stages:
        audit_json_p = dump_dir / "model-audit.json"
        audit_md_p = dump_dir / "model-audit.md"
        disk_aud = (
            _validate_audit_report_on_disk(dump_dir, expected_sha=cand_sha)
            if cand_sha
            else {"ok": False}
        )
        if disk_aud.get("ok") and disk_aud.get("counts") is not None:
            evidence["audit"] = {
                "path": _rel_or_str(audit_json_p, ws),
                "md_path": _rel_or_str(audit_md_p, ws),
                "evidence_model_sha256": str(disk_aud["model_sha256"]),
                "counts": dict(disk_aud["counts"]),
                "hint_only": True,
            }
            audit_possible_mismatch_items = list(disk_aud.get("possible_mismatch_items") or [])
        else:
            prev_aud = prior_ev.get("audit")
            prev_aud_sha = (
                str(prev_aud.get("evidence_model_sha256") or "").strip().lower()
                if isinstance(prev_aud, dict)
                else ""
            )
            disk_aud_prev = (
                _validate_audit_report_on_disk(dump_dir, expected_sha=prev_aud_sha)
                if (cand_sha and prior_round_sha == cand_sha.lower() and prev_aud_sha)
                else {"ok": False}
            )
            if disk_aud_prev.get("ok") and disk_aud_prev.get("counts") is not None:
                preserved_aud = dict(prev_aud)
                preserved_aud["evidence_model_sha256"] = str(disk_aud_prev["model_sha256"])
                preserved_aud["counts"] = dict(disk_aud_prev["counts"])
                preserved_aud["hint_only"] = True
                evidence["audit"] = preserved_aud
                audit_possible_mismatch_items = list(disk_aud_prev.get("possible_mismatch_items") or [])
            else:
                f_stages.append("audit")

    if "review" in eff_enabled and "review" not in f_stages:
        rev_ev_written = False
        if isinstance(review_result, dict) and cand_sha:
            r_verdict = str(review_result.get("verdict") or "").strip().lower()
            r_must_fix = [str(x).strip() for x in (review_result.get("must_fix") or []) if str(x).strip()]
            r_notes = [str(x).strip() for x in (review_result.get("notes") or []) if str(x).strip()]
            if r_verdict in ("pass", "revise"):
                if r_must_fix and r_verdict == "pass":
                    r_verdict = "revise"
                review_pack_p = dump_dir / "model-review-pack.md"
                rp_file_sha: str | None = None
                if review_pack_p.is_file() and review_pack_p.stat().st_size > 0:
                    rp_file_sha = hashlib.sha256(review_pack_p.read_bytes()).hexdigest()
                eff_rmode = review_mode or (existing or {}).get("review_mode")
                eff_rnote = review_note if review_note is not None else (existing or {}).get("review_note")
                if eff_rmode == "same_family_fallback" and not (
                    eff_rnote and "未能异族审查" in str(eff_rnote)
                ):
                    eff_rnote = "未能异族审查（当前仅单一模型家族可用，已按同家族回退执行）"
                eff_att_list = review_attached_files
                if not eff_att_list:
                    tmp_att_p = dump_dir / ".tmp_review_attached.json"
                    if tmp_att_p.is_file():
                        try:
                            parsed_tmp_att = json.loads(tmp_att_p.read_text(encoding="utf-8"))
                            if isinstance(parsed_tmp_att, list):
                                eff_att_list = [x for x in parsed_tmp_att if isinstance(x, dict)]
                        except (ValueError, OSError):
                            eff_att_list = None
                rev_ev: dict[str, Any] = {
                    "review_pack_path": _rel_or_str(review_pack_p, ws) if review_pack_p.is_file() else None,
                    "review_pack_sha256": rp_file_sha,
                    "evidence_model_sha256": cand_sha,
                    "verdict": r_verdict,
                    "summary": str(review_result.get("summary") or "").strip(),
                    "must_fix_count": len(r_must_fix),
                    "must_fix": r_must_fix,
                    "notes_count": len(r_notes),
                    "notes": r_notes,
                    "review_mode": eff_rmode,
                    "modeling_model": modeling_model or (existing or {}).get("modeling_model"),
                    "reviewer_model": reviewer_model or (existing or {}).get("reviewer_model"),
                    "review_note": eff_rnote,
                }
                if isinstance(eff_att_list, list) and eff_att_list:
                    rev_ev["attached_files"] = list(eff_att_list)
                    for att in eff_att_list:
                        if (
                            isinstance(att, dict)
                            and Path(str(att.get("path") or "")).name.lower() == "model-review-pack.md"
                        ):
                            inj_sha = str(att.get("injected_sha256") or "").strip().lower()
                            if att.get("exists") and _SHA64_RE.match(inj_sha):
                                rev_ev["injected_review_pack_sha256"] = inj_sha
                            break
                evidence["review"] = rev_ev
                rev_ev_written = True
        if not rev_ev_written:
            prev_rev = prior_ev.get("review")
            prev_rev_sha = (
                str(prev_rev.get("evidence_model_sha256") or "").strip().lower()
                if isinstance(prev_rev, dict)
                else ""
            )
            if cand_sha and prev_rev_sha == cand_sha.lower():
                evidence["review"] = dict(prev_rev)
            else:
                f_stages.append("review")

    verify_by_sha = _collect_verify_by_sha(existing)
    fb_calc_engine = "libreoffice"
    fb_independent_verify = False
    if ok_read and cand_sha and check_matched and "check" not in f_stages and "recalc" not in f_stages:
        if parsed_check_meta_matched is not None and isinstance(
            parsed_check_meta_matched.get("independent_verify"), bool
        ):
            fb_independent_verify = parsed_check_meta_matched["independent_verify"]
            fb_calc_engine = str(parsed_check_meta_matched.get("calc_engine") or "").strip() or (
                "libreoffice+gridcraft" if fb_independent_verify else "libreoffice"
            )
        elif cand_sha.lower() in verify_by_sha:
            fb_entry = verify_by_sha[cand_sha.lower()]
            fb_independent_verify = bool(fb_entry.get("independent_verify", False))
            fb_calc_engine = str(fb_entry.get("calc_engine") or "").strip() or (
                "libreoffice+gridcraft" if fb_independent_verify else "libreoffice"
            )
    if check_matched and isinstance(evidence.get("check"), dict):
        evidence["check"]["calc_engine"] = fb_calc_engine
        evidence["check"]["independent_verify"] = fb_independent_verify
    if ok_read and cand_sha:
        verify_by_sha[cand_sha.lower()] = {
            "independent_verify": fb_independent_verify,
            "calc_engine": fb_calc_engine,
        }

    round_entry = {
        "round_index": len(rounds) + 1,
        "kind": kind,
        "run_id": eff_run_id,
        "candidate_path": _rel_or_str(cand, ws),
        "model_sha256": cand_sha,
        "calc_engine": fb_calc_engine,
        "independent_verify": fb_independent_verify,
        "failed_stages": f_stages,
        **({"counts": parsed_check_counts} if parsed_check_counts is not None else {}),
        "evidence": evidence,
        "reason": reason or "stage timed out or returned empty before generating report",
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    rounds.append(round_entry)

    final_status = "delivered_with_open_issues" if ok_read else "failed_unusable"
    needs_excel_recalc_fb = False
    if ok_read and "recalc" in f_stages:
        try:
            xml_m = model_fingerprint._read_xml_metadata(cand)
            needs_excel_recalc_fb = bool((xml_m.get("calc_properties") or {}).get("full_calc_on_load"))
        except Exception:
            needs_excel_recalc_fb = False
    fallback_findings: list[dict[str, Any]] = []
    if missing_required_sheets:
        _add_finding(
            fallback_findings,
            "C01",
            "actionable",
            f"full-coverage ({eff_mode}) missing required worksheets per model-spec.md: {', '.join(missing_required_sheets)}",
        )
    preserved_rev = evidence.get("review")
    if isinstance(preserved_rev, dict):
        for mf in preserved_rev.get("must_fix") or ():
            mf_s = str(mf or "").strip()
            if mf_s:
                _add_finding(fallback_findings, "REVIEW", "actionable", mf_s)
    existing_rem_lines: list[str] = []
    if cand_sha and prior_round_sha == cand_sha.lower() and rem_path.is_file():
        for ln in rem_path.read_text(encoding="utf-8").splitlines():
            if (
                ln.startswith("> - ")
                and "[阶段降级记录]" not in ln
                and "[补充说明]" not in ln
                and "[不可读错误]" not in ln
                and "[公式重算提示]" not in ln
                and "[AUDIT" not in ln
                and "[历史数字核验" not in ln
                and "[REVIEW" not in ln
                and (not missing_required_sheets or "[C01 " not in ln)
            ):
                existing_rem_lines.append(ln)
    rem_text = _render_remaining_issues_md(
        fallback_findings,
        f_stages,
        cand_sha,
        audit_possible_mismatches=audit_possible_mismatch_items,
        needs_excel_recalc_note=needs_excel_recalc_fb,
        full_calc_on_load=needs_excel_recalc_fb,
    )
    if existing_rem_lines:
        rem_text = rem_text.rstrip() + "\n" + "\n".join(existing_rem_lines) + "\n"
    if reason:
        rem_text += f"> - `[补充说明]` {reason}\n"
    if not ok_read:
        rem_text += f"> - `[不可读错误]` {read_msg}\n"
    rem_path.write_text(rem_text, encoding="utf-8")

    ledger = {
        "schema_version": 2,
        "workflow": eff_workflow,
        "mode": eff_mode,
        "ticker": ticker.strip().upper(),
        "run_id": eff_run_id,
        "baseline_path": (
            _rel_or_str(base_p, ws) if base_p else (existing or {}).get("baseline_path")
        ),
        "baseline_sha256": base_sha or (existing or {}).get("baseline_sha256"),
        "calc_engine": fb_calc_engine,
        "independent_verify": fb_independent_verify,
        "independent_verify_by_sha256": {
            sha_k: bool(v["independent_verify"]) for sha_k, v in sorted(verify_by_sha.items())
        },
        "enabled_stages": eff_enabled,
        "fix_rounds": eff_fix,
        "failed_stages": f_stages,
        "missing_required_sheets": missing_required_sheets,
        "rounds": rounds,
        "final_status": final_status,
        "final_model_path": _rel_or_str(cand, ws) if ok_read else None,
        "final_model_sha256": cand_sha if ok_read else None,
        "remaining_issues_path": _rel_or_str(rem_path, ws),
    }
    if isinstance(preserved_rev, dict):
        for rk in ("review_mode", "review_note", "modeling_model", "reviewer_model"):
            rv = preserved_rev.get(rk) or (existing or {}).get(rk)
            if rv:
                ledger[rk] = rv
    ledger_path.write_text(json.dumps(ledger, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        "status": "ok",
        "final_status": final_status,
        "ledger_path": str(ledger_path),
        "remaining_issues_path": str(rem_path),
        "model_sha256": cand_sha,
        "failed_stages": f_stages,
        "missing_required_sheets": missing_required_sheets,
        "ledger": ledger,
    }


def _resolve_ws_path(workspace: Path, raw: str | None) -> Path | None:
    if not raw:
        return None
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (workspace / p).resolve()


def verify_done(
    *,
    workspace_dir: str | Path,
    ticker: str,
    research_dir: str | Path,
    expected_run_id: str | None = None,
    expected_workflow: str | None = None,
    expected_mode: str | None = None,
    manual: bool = False,
) -> dict[str, Any]:
    """Authoritative 4-point closure verifier reading ``<R>/model_dump/model-verification.json`` (§3.2)."""
    ws = Path(workspace_dir).expanduser().resolve()
    rdir = Path(research_dir).expanduser().resolve()
    dump_dir = rdir / "model_dump"
    ledger_path = dump_dir / "model-verification.json"
    errors: list[str] = []

    if not ledger_path.is_file():
        return {"ok": False, "errors": [f"missing terminal ledger: {ledger_path}"]}

    try:
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "errors": [f"corrupt model-verification.json: {exc}"]}

    # 0. Caller workflow & ticker alignment (cannot bypass workflow-specific gates via ledger spoofing)
    ledger_wf = str(ledger.get("workflow") or "").strip()
    want_wf = str(expected_workflow or "").strip()
    if want_wf and ledger_wf != want_wf:
        errors.append(
            f"workflow mismatch: expected {want_wf!r}, ledger has {ledger_wf!r}"
        )
    want_tk = ticker.strip().upper()
    ledger_tk = str(ledger.get("ticker") or "").strip().upper()
    if want_tk and ledger_tk != want_tk:
        errors.append(
            f"ticker mismatch: expected {want_tk!r}, ledger has {ledger_tk!r}"
        )
    want_mode = str(expected_mode or "").strip().lower()
    ledger_mode = str(ledger.get("mode") or "").strip().lower()
    if want_mode:
        if want_mode not in ("build", "update"):
            errors.append(f"invalid expected_mode: {want_mode!r} (expected 'build' or 'update')")
        elif ledger_mode != want_mode:
            errors.append(
                f"mode mismatch: expected {want_mode!r}, ledger has {ledger_mode or '<missing>'!r}"
            )

    # 1. run_id & manual downgrade check
    ledger_run_id = ledger.get("run_id")
    if expected_run_id:
        if ledger_run_id != expected_run_id:
            errors.append(
                f"run_id mismatch: expected {expected_run_id!r}, ledger has {ledger_run_id!r}"
            )
    elif manual:
        if ledger_run_id is not None and str(ledger_run_id).strip() != "":
            errors.append(
                f"manual verify-done requires empty run_id in ledger, got {ledger_run_id!r}"
            )

    # 4. fix_rounds (0..2 allowed) & final_status check
    fix_rounds = ledger.get("fix_rounds")
    if not isinstance(fix_rounds, int) or not (0 <= fix_rounds <= 2):
        errors.append(f"invalid fix_rounds={fix_rounds!r} (must be integer in 0..2)")

    final_status = str(ledger.get("final_status") or "")
    if final_status not in ("pass", "delivered_with_open_issues"):
        errors.append(f"terminal final_status={final_status!r} is not deliverable (expected pass or delivered_with_open_issues)")

    # 2. Model path, readability, and live SHA-256 alignment
    final_model_raw = ledger.get("final_model_path")
    final_model_sha = str(ledger.get("final_model_sha256") or "").strip().lower()
    final_model_p = _resolve_ws_path(ws, final_model_raw)
    if final_model_p is None or not final_model_p.is_file():
        errors.append(f"final_model_path missing on disk: {final_model_raw!r}")
    else:
        try:
            rel_model = final_model_p.relative_to(ws).as_posix()
            if not rel_model.startswith("model/"):
                errors.append(f"final_model_path must reside under workspace model/: got {rel_model!r}")
        except ValueError:
            errors.append(f"final_model_path escapes workspace directory: {final_model_p}")
        ok_read, read_msg = model_readable.check_workbook_readable(final_model_p)
        if not ok_read:
            errors.append(f"final_model_path unreadable: {read_msg}")
        else:
            disk_sha = model_fingerprint.file_sha256(final_model_p)
            if disk_sha != final_model_sha:
                errors.append(
                    f"final_model_sha256 mismatch: disk={disk_sha} vs ledger={final_model_sha}"
                )

    # Check remaining-issues.md when delivered_with_open_issues
    rem_path = dump_dir / "remaining-issues.md"
    rem_text = ""
    if final_status == "delivered_with_open_issues":
        if not rem_path.is_file() or rem_path.stat().st_size == 0:
            errors.append(f"delivered_with_open_issues requires non-empty {rem_path}")
        else:
            rem_text = rem_path.read_text(encoding="utf-8")

    # 3. Completed vs failed stages on last round (shared for modeling and report_revision!)
    rounds = list(ledger.get("rounds") or [])
    if not rounds:
        errors.append("ledger rounds[] is empty")
    else:
        last_round = rounds[-1]
        last_cand_p = _resolve_ws_path(ws, last_round.get("candidate_path"))
        if final_model_p is not None and (last_cand_p is None or last_cand_p != final_model_p):
            errors.append(
                f"last round candidate_path ({last_round.get('candidate_path')!r}) != final_model_path ({final_model_raw!r})"
            )
        last_sha = str(last_round.get("model_sha256") or "").strip().lower()
        if final_model_sha and last_sha != final_model_sha:
            errors.append(
                f"last round model_sha256 ({last_sha}) != final_model_sha256 ({final_model_sha})"
            )

        raw_round_failed = last_round.get("failed_stages")
        raw_top_failed = ledger.get("failed_stages")
        if raw_round_failed is not None and not isinstance(raw_round_failed, list):
            errors.append("last round failed_stages must be a list")
            round_failed: list[str] = []
        else:
            round_failed = [str(s).strip() for s in (raw_round_failed or []) if str(s).strip()]
        if raw_top_failed is not None and not isinstance(raw_top_failed, list):
            errors.append("top-level failed_stages must be a list")
            top_failed: list[str] = []
        else:
            top_failed = [str(s).strip() for s in (raw_top_failed or []) if str(s).strip()]
        raw_enabled = ledger.get("enabled_stages")
        enabled_stages = list(raw_enabled) if isinstance(raw_enabled, list) else []
        required_stages = ["check", "consensus"]
        for req_st in required_stages:
            if req_st not in enabled_stages:
                errors.append(f"ledger enabled_stages missing required stage {req_st!r}")
        stages_to_verify = list(dict.fromkeys([*required_stages, *enabled_stages]))
        evidence = last_round.get("evidence") or {}

        for st in round_failed:
            if st not in top_failed:
                errors.append(f"failed stage {st!r} missing from top-level failed_stages")
        for st in top_failed:
            if st not in round_failed:
                errors.append(f"top-level failed stage {st!r} missing from last round failed_stages")
        # Only stages verified in BOTH the last round and top-level failed_stages may exempt evidence.
        verified_failed = [st for st in round_failed if st in top_failed]
        all_failed = list(dict.fromkeys([*round_failed, *top_failed]))
        for st in all_failed:
            if final_status != "delivered_with_open_issues":
                errors.append(f"ledger has failed stage {st!r} but final_status is {final_status!r}")
            if rem_text:
                if st not in rem_text:
                    errors.append(f"failed stage {st!r} not recorded in remaining-issues.md")
                if final_model_sha and final_model_sha[:12] not in rem_text:
                    errors.append("candidate model SHA-256 not recorded in remaining-issues.md")

        # Verify each completed enabled stage has real on-disk artifact + self-recorded hash & counts match!
        for st in stages_to_verify:
            if st in verified_failed:
                continue
            if st == "check":
                chk_p = dump_dir / "model-check.md"
                if not chk_p.is_file() or chk_p.stat().st_size == 0:
                    errors.append(f"completed stage 'check' missing non-empty {chk_p}")
                else:
                    parsed_chk = _parse_check_md_meta(chk_p)
                    if parsed_chk is None:
                        errors.append(f"model-check.md is missing self-recorded candidate_sha256 metadata: {chk_p}")
                    else:
                        rpt_sha = str(parsed_chk.get("candidate_sha256") or "").lower()
                        if final_model_sha and rpt_sha != final_model_sha:
                            errors.append(
                                f"stale model-check.md: report sha256 ({rpt_sha}) != final_model_sha256 ({final_model_sha})"
                            )
                        # 3-way run_id consistency: expected_run_id, ledger run_id, and report run_id (Codex R2 #8)
                        rpt_rid = parsed_chk.get("run_id")
                        if expected_run_id and rpt_rid != expected_run_id:
                            errors.append(
                                f"stale model-check.md: report run_id ({rpt_rid!r}) != expected_run_id ({expected_run_id!r})"
                            )
                        elif ledger_run_id and rpt_rid != ledger_run_id:
                            errors.append(
                                f"stale model-check.md: report run_id ({rpt_rid!r}) != ledger run_id ({ledger_run_id!r})"
                            )
                        # Strict 4-class counts verification between report and ledger
                        _four_keys = ("actionable", "baseline_legacy", "missing_evidence", "not_applicable")
                        rpt_counts = parsed_chk.get("counts")
                        ledger_counts = (evidence.get("check") or {}).get("counts") or last_round.get("counts")
                        if not isinstance(rpt_counts, dict) or not all(
                            k in rpt_counts and isinstance(rpt_counts[k], int) for k in _four_keys
                        ):
                            errors.append("model-check.md is missing complete 4-class counts metadata")
                        elif not isinstance(ledger_counts, dict) or not all(
                            k in ledger_counts and isinstance(ledger_counts[k], int) for k in _four_keys
                        ):
                            errors.append("ledger is missing complete 4-class counts for completed stage 'check'")
                        else:
                            for k_cnt in _four_keys:
                                if int(rpt_counts[k_cnt]) != int(ledger_counts[k_cnt]):
                                    errors.append(
                                        f"model-check.md count mismatch for {k_cnt}: report={rpt_counts[k_cnt]} vs ledger={ledger_counts[k_cnt]}"
                                    )
                            if final_status == "pass" and int(rpt_counts["actionable"]) != 0:
                                errors.append(
                                    f"final_status='pass' conflicts with model-check.md actionable={rpt_counts['actionable']}"
                                )
                ev_sha = (evidence.get("check") or {}).get("evidence_model_sha256")
                if not ev_sha:
                    errors.append("completed stage 'check' missing evidence_model_sha256 in ledger")
                elif final_model_sha and str(ev_sha).lower() != final_model_sha:
                    errors.append(f"check evidence sha {ev_sha} != final_model_sha256 {final_model_sha}")
            elif st == "consensus":
                cj_p = dump_dir / "consensus-diff.json"
                cm_p = dump_dir / "consensus-diff.md"
                if not cj_p.is_file() or cj_p.stat().st_size == 0 or not cm_p.is_file() or cm_p.stat().st_size == 0:
                    errors.append(f"completed stage 'consensus' missing non-empty consensus-diff.json/.md in {dump_dir}")
                else:
                    try:
                        cd = json.loads(cj_p.read_text(encoding="utf-8"))
                        if final_model_sha and str(cd.get("model_sha256") or "").lower() != final_model_sha:
                            errors.append(
                                f"consensus-diff.json model_sha256 ({cd.get('model_sha256')}) != final_model_sha256 ({final_model_sha})"
                            )
                        cm_text = cm_p.read_text(encoding="utf-8")
                        if final_model_sha and final_model_sha[:12] not in cm_text:
                            errors.append(
                                f"consensus-diff.md does not record final_model_sha256 ({final_model_sha[:12]})"
                            )
                    except Exception as exc:
                        errors.append(f"corrupt consensus-diff.json: {exc}")
                ev_c_sha = (evidence.get("consensus") or {}).get("evidence_model_sha256")
                if not ev_c_sha:
                    errors.append("completed stage 'consensus' missing evidence_model_sha256 in ledger")
                elif final_model_sha and str(ev_c_sha).lower() != final_model_sha:
                    errors.append(f"consensus evidence sha {ev_c_sha} != final_model_sha256 {final_model_sha}")
            elif st == "audit":
                ev_audit = evidence.get("audit") or {}
                disk_aud = _validate_audit_report_on_disk(dump_dir)
                if not disk_aud.get("ok"):
                    for aerr in disk_aud.get("errors") or ():
                        errors.append(f"completed stage 'audit': {aerr}")
                else:
                    a_sha = str(disk_aud["model_sha256"] or "").strip().lower()
                    ev_a_sha = str(ev_audit.get("evidence_model_sha256") or "").strip().lower()
                    if not ev_a_sha:
                        errors.append("completed stage 'audit' missing evidence_model_sha256 in ledger")
                    elif a_sha and ev_a_sha != a_sha:
                        errors.append(f"audit evidence sha {ev_a_sha} != model-audit.json model_sha256 {a_sha}")
                    # Counts consistency between model-audit.json, model-audit.md (verified above), and ledger
                    a_counts = disk_aud["counts"] or {}
                    l_counts = ev_audit.get("counts") or {}
                    for ck in ("MATCH", "POSSIBLE_MISMATCH", "MISSING_EVIDENCE"):
                        if ck not in l_counts or int(l_counts[ck]) != int(a_counts[ck]):
                            errors.append(
                                f"model-audit.json count mismatch for {ck}: report={a_counts.get(ck)} vs ledger={l_counts.get(ck)}"
                            )
                    if int(a_counts.get("POSSIBLE_MISMATCH") or 0) > 0:
                        if final_status != "delivered_with_open_issues":
                            errors.append(
                                f"final_status={final_status!r} conflicts with POSSIBLE_MISMATCH={a_counts['POSSIBLE_MISMATCH']} (must surface in remaining-issues.md)"
                            )
                        else:
                            rem_lines = rem_text.splitlines()
                            pm_raw_items = [
                                it
                                for it in ((disk_aud.get("doc") or {}).get("items") or ())
                                if isinstance(it, dict) and str(it.get("verdict") or "").strip() == "POSSIBLE_MISMATCH"
                            ]
                            for pm_it in pm_raw_items:
                                cell_ref = f"{pm_it.get('sheet')}!{pm_it.get('cell')}"
                                cite_s = str(pm_it.get("citation_note") or pm_it.get("source") or "").strip()
                                mod_v = pm_it.get("model_value")
                                exp_v = pm_it.get("expected_value")
                                quote_s = str(pm_it.get("quote") or "").strip().replace("\n", " ")
                                if not cite_s or cite_s in ("none", "未标出处"):
                                    errors.append(
                                        f"POSSIBLE_MISMATCH for {cell_ref} missing cited source in model-audit.json"
                                    )
                                if not (isinstance(mod_v, (int, float)) and not isinstance(mod_v, bool)):
                                    errors.append(
                                        f"POSSIBLE_MISMATCH for {cell_ref} missing numeric model_value in model-audit.json"
                                    )
                                if not (isinstance(exp_v, (int, float)) and not isinstance(exp_v, bool)):
                                    errors.append(
                                        f"POSSIBLE_MISMATCH for {cell_ref} missing numeric expected_value in model-audit.json"
                                    )
                                if not quote_s:
                                    errors.append(
                                        f"POSSIBLE_MISMATCH for {cell_ref} missing source excerpt quote in model-audit.json"
                                    )
                                matched_lines = [
                                    ln for ln in rem_lines if "POSSIBLE_MISMATCH" in ln and cell_ref in ln
                                ]
                                if not matched_lines:
                                    errors.append(
                                        f"remaining-issues.md missing POSSIBLE_MISMATCH entry for {cell_ref}"
                                    )
                                    continue
                                line_blob = "\n".join(matched_lines)
                                if cite_s and cite_s not in line_blob:
                                    errors.append(
                                        f"remaining-issues.md POSSIBLE_MISMATCH for {cell_ref} missing cited source ({cite_s})"
                                    )
                                if isinstance(mod_v, (int, float)) and not isinstance(mod_v, bool):
                                    mod_fmt = f"{float(mod_v):,.2f}"
                                    if mod_fmt not in line_blob and str(mod_v) not in line_blob:
                                        errors.append(
                                            f"remaining-issues.md POSSIBLE_MISMATCH for {cell_ref} missing model value ({mod_fmt})"
                                        )
                                if isinstance(exp_v, (int, float)) and not isinstance(exp_v, bool):
                                    exp_fmt = f"{float(exp_v):,.2f}"
                                    if exp_fmt not in line_blob and str(exp_v) not in line_blob:
                                        errors.append(
                                            f"remaining-issues.md POSSIBLE_MISMATCH for {cell_ref} missing source value ({exp_fmt})"
                                        )
                                if quote_s:
                                    q_trunc = (quote_s[:177] + "...") if len(quote_s) > 180 else quote_s
                                    if "原文摘录：" not in line_blob or (q_trunc not in line_blob and quote_s not in line_blob):
                                        errors.append(
                                            f"remaining-issues.md POSSIBLE_MISMATCH for {cell_ref} missing source excerpt"
                                        )
                    # Direct adjacent-round version chaining (NEVER trusts ledger flags):
                    # Either matches final_model_sha256 directly, OR walks every adjacent pair
                    # of rounds back to an anchor round directly audited with model_sha256 == a_sha,
                    # requiring a full 64-hex candidate SHA on EVERY hop and exact historical cell equality.
                    if final_model_sha and a_sha and a_sha != final_model_sha:
                        if str(last_round.get("kind") or "") != "report_revision":
                            errors.append(
                                f"stale model-audit.json: audit sha ({a_sha}) != final_model_sha256 ({final_model_sha})"
                            )
                        else:
                            chain_ok = False
                            idx = len(rounds) - 1
                            while idx >= 0:
                                cur_r = rounds[idx] if isinstance(rounds[idx], dict) else {}
                                cur_mod_sha = str(cur_r.get("model_sha256") or "").strip().lower()
                                cur_cand_p = _resolve_ws_path(ws, cur_r.get("candidate_path"))
                                cur_failed = [
                                    str(s).strip()
                                    for s in (cur_r.get("failed_stages") or [])
                                    if str(s).strip()
                                ]
                                cur_aud = (cur_r.get("evidence") or {}).get("audit")
                                if "audit" in cur_failed or not isinstance(cur_aud, dict):
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: missing or failed audit evidence"
                                    )
                                    break
                                if not _SHA64_RE.match(cur_mod_sha):
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: missing or invalid 64-hex model_sha256 ({cur_mod_sha!r})"
                                    )
                                    break
                                cur_ev_sha = str(cur_aud.get("evidence_model_sha256") or "").strip().lower()
                                cur_cnts = cur_aud.get("counts") or {}
                                if cur_ev_sha != a_sha:
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: evidence_model_sha256 ({cur_ev_sha[:12]}) != {a_sha[:12]}"
                                    )
                                    break
                                if not all(
                                    isinstance(cur_cnts.get(ck), int) and not isinstance(cur_cnts.get(ck), bool) and int(cur_cnts[ck]) >= 0
                                    for ck in ("MATCH", "POSSIBLE_MISMATCH", "MISSING_EVIDENCE")
                                ):
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: invalid audit counts ({cur_cnts!r})"
                                    )
                                    break
                                if cur_cand_p is None or not cur_cand_p.is_file():
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: candidate workbook missing on disk ({cur_r.get('candidate_path')!r})"
                                    )
                                    break
                                # Reached anchor round directly audited against a_sha
                                if cur_mod_sha == a_sha:
                                    live_anchor_sha = model_fingerprint.file_sha256(cur_cand_p).lower()
                                    if live_anchor_sha != a_sha:
                                        errors.append(
                                            f"report_revision audit chain broken at anchor round {idx}: disk SHA ({live_anchor_sha[:12]}) != audit SHA ({a_sha[:12]})"
                                        )
                                        break
                                    chain_ok = True
                                    break
                                # Otherwise this round MUST be a report_revision whose historical cells
                                # match its direct predecessor rounds[idx - 1] on disk with full 64-hex SHAs.
                                if str(cur_r.get("kind") or "") != "report_revision":
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: non-revision round {cur_mod_sha[:12]} != {a_sha[:12]}"
                                    )
                                    break
                                if idx == 0:
                                    errors.append(
                                        "report_revision audit chain reached round 0 without finding direct audited anchor"
                                    )
                                    break
                                prev_r = rounds[idx - 1] if isinstance(rounds[idx - 1], dict) else {}
                                prev_mod_sha = str(prev_r.get("model_sha256") or "").strip().lower()
                                if not _SHA64_RE.match(prev_mod_sha):
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: predecessor round {idx - 1} missing or invalid 64-hex model_sha256 ({prev_mod_sha!r})"
                                    )
                                    break
                                prev_cand_p = _resolve_ws_path(ws, prev_r.get("candidate_path"))
                                cmp = _compare_adjacent_historical_cells(
                                    prev_cand_p,
                                    cur_cand_p,
                                    ticker=want_tk or ledger_tk,
                                    expected_prev_sha=prev_mod_sha,
                                    expected_cur_sha=cur_mod_sha,
                                )
                                if not cmp.get("ok"):
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: cannot compare adjacent candidates ({cmp.get('reason')})"
                                    )
                                    break
                                if cmp.get("historical_changed"):
                                    errors.append(
                                        f"report_revision audit chain broken at round {idx}: modified historical cells ({', '.join((cmp.get('changed_cells') or [])[:5])}) without fresh model-audit.json"
                                    )
                                    break
                                idx -= 1
                            if not chain_ok and not any("report_revision" in e for e in errors):
                                errors.append(
                                    f"report_revision reused model-audit.json ({a_sha[:12]}) has no unbroken chain to a valid audited round"
                                )
            elif st == "review":
                rp_p = dump_dir / "model-review-pack.md"
                ev_rev = evidence.get("review") or {}
                if not rp_p.is_file() or rp_p.stat().st_size == 0:
                    errors.append(f"completed stage 'review' missing non-empty {rp_p}")
                else:
                    rp_bytes = rp_p.read_bytes()
                    rp_text = rp_bytes.decode("utf-8", errors="replace")
                    m_rp_sha = _AUDIT_MD_SHA_RE.search(rp_text)
                    if not m_rp_sha:
                        errors.append(
                            "model-review-pack.md missing structured full 64-hex model_sha256 metadata field"
                        )
                    elif final_model_sha and m_rp_sha.group(1).lower() != final_model_sha:
                        errors.append(
                            f"model-review-pack.md model_sha256 ({m_rp_sha.group(1).lower()}) != final_model_sha256 ({final_model_sha})"
                        )
                    live_rp_sha = hashlib.sha256(rp_bytes).hexdigest().lower()
                    recorded_rp_sha = str(ev_rev.get("review_pack_sha256") or "").strip().lower()
                    if recorded_rp_sha and live_rp_sha != recorded_rp_sha:
                        errors.append(
                            f"model-review-pack.md file digest ({live_rp_sha[:12]}) != ledger review_pack_sha256 ({recorded_rp_sha[:12]})"
                        )
                    att_list = ev_rev.get("attached_files")
                    rp_att = None
                    if isinstance(att_list, list):
                        for att in att_list:
                            if not isinstance(att, dict):
                                continue
                            att_p = str(att.get("path") or "").strip()
                            if att_p and Path(att_p).name.lower() == "model-review-pack.md":
                                rp_att = att
                                break
                    if rp_att is None:
                        if not (
                            "p1_ledger" in verified_failed
                            and att_list is None
                            and bool(recorded_rp_sha)
                            and live_rp_sha == recorded_rp_sha
                        ):
                            errors.append(
                                "completed stage 'review' missing injected attachment record for model-review-pack.md"
                            )
                    elif not rp_att.get("exists"):
                        errors.append(
                            f"completed stage 'review' failed to read model-review-pack.md at injection (status={rp_att.get('status')!r})"
                        )
                    else:
                        att_inj_sha = str(rp_att.get("injected_sha256") or "").strip().lower()
                        if not _SHA64_RE.match(att_inj_sha):
                            errors.append(
                                "completed stage 'review' missing valid 64-hex injected_sha256 for model-review-pack.md"
                            )
                        elif live_rp_sha != att_inj_sha:
                            errors.append(
                                f"model-review-pack.md file digest ({live_rp_sha[:12]}) != injected_sha256 ({att_inj_sha[:12]})"
                            )
                ev_r_sha = str(ev_rev.get("evidence_model_sha256") or "").strip().lower()
                if not ev_r_sha:
                    errors.append("completed stage 'review' missing evidence_model_sha256 in ledger")
                elif final_model_sha and ev_r_sha != final_model_sha:
                    errors.append(f"review evidence sha {ev_r_sha} != final_model_sha256 {final_model_sha}")
                r_verdict = str(ev_rev.get("verdict") or "").strip().lower()
                if r_verdict not in ("pass", "revise"):
                    errors.append(f"completed stage 'review' invalid verdict: {r_verdict!r}")
                elif final_status == "pass" and (r_verdict != "pass" or int(ev_rev.get("must_fix_count") or 0) != 0):
                    errors.append(
                        f"final_status='pass' conflicts with review verdict={r_verdict!r}, must_fix_count={ev_rev.get('must_fix_count')}"
                    )
                r_mode = str(ev_rev.get("review_mode") or ledger.get("review_mode") or "").strip()
                if r_mode == "same_family_fallback":
                    r_note = str(ev_rev.get("review_note") or ledger.get("review_note") or "")
                    if "未能异族审查" not in r_note:
                        errors.append("same_family_fallback review must record '未能异族审查' note in ledger")

        # Deep-update note rules (§3.2 item 3)
        effective_wf = want_wf or ledger_wf
        if effective_wf == "earnings-deep-update":
            for note_stage, fname in (("mapping", "mapping.md"), ("model_delta", "model-delta.md")):
                np = rdir / fname
                exists_ok = np.is_file() and np.stat().st_size >= 50
                if final_status == "pass" and not exists_ok:
                    errors.append(f"earnings-deep-update pass requires >=50B {fname}")
                elif final_status == "delivered_with_open_issues" and not exists_ok:
                    if note_stage not in verified_failed or note_stage not in rem_text:
                        errors.append(
                            f"missing {fname} on delivered_with_open_issues must record {note_stage!r} in failed_stages and remaining-issues.md"
                        )

        # Full-coverage required worksheet gate: independently re-read candidate workbook on disk
        if effective_wf == "full-coverage":
            if not want_mode:
                errors.append(
                    "full-coverage verify-done requires explicit --expected-mode ('build' or 'update'); "
                    "refusing to trust self-reported ledger mode"
                )
            if final_model_p is not None and final_model_p.is_file():
                if want_mode in ("build", "update"):
                    fc_mode = want_mode
                else:
                    fc_mode = ledger_mode
                    if fc_mode not in ("build", "update"):
                        fc_mode = "build" if not ledger.get("baseline_path") else "update"
                ok_sh, sh_names, sh_err = _read_workbook_sheet_names(final_model_p)
                if not ok_sh:
                    errors.append(f"full-coverage final model sheets unreadable on disk: {sh_err}")
                else:
                    fc_missing = _missing_full_coverage_sheets(sh_names, fc_mode)
                    if fc_missing:
                        errors.append(
                            f"full-coverage ({fc_mode}) final model missing required worksheets on disk: {', '.join(fc_missing)}"
                        )

    # Keep verify-done strictly read-only: round artifact cleanup is triggered
    # only after full delivery verification (dalton_check_done) passes.
    return {
        "ok": len(errors) == 0,
        "final_status": final_status,
        "fix_rounds": fix_rounds,
        "final_model_path": final_model_raw,
        "final_model_sha256": final_model_sha,
        "failed_stages": ledger.get("failed_stages") or [],
        "cleaned_files": [],
        "errors": errors,
    }


def _load_json_arg_or_file(raw: str) -> Any:
    """Load a JSON CLI argument from inline JSON text or a file path.

    Checks ``{`` / ``[`` prefix before touching the filesystem and guards
    ``Path.is_file()`` against ``OSError`` (e.g. ``ENAMETOOLONG`` on Python <= 3.12).
    """
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(stripped)
    rp = Path(raw)
    try:
        is_file = rp.is_file()
    except OSError:
        is_file = False
    if is_file:
        return json.loads(rp.read_text(encoding="utf-8"))
    return json.loads(raw)


def _parse_cli_review_json_args(
    review_json_arg: str | None,
    review_attached_files_json_arg: str | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None, str | None]:
    """Parse ``--review-json`` and ``--review-attached-files-json`` identically for update-p1 and write-ledger."""
    rev_obj: dict[str, Any] | None = None
    if review_json_arg:
        try:
            parsed_rev = _load_json_arg_or_file(review_json_arg)
        except (ValueError, OSError) as exc:
            return None, None, f"failed to read/parse --review-json: {exc}"
        if not isinstance(parsed_rev, dict):
            return None, None, "--review-json must decode to a JSON object"
        rev_obj = parsed_rev

    rev_att_list: list[dict[str, Any]] | None = None
    if review_attached_files_json_arg:
        try:
            parsed_att = _load_json_arg_or_file(review_attached_files_json_arg)
        except (ValueError, OSError) as exc:
            return None, None, f"failed to read/parse --review-attached-files-json: {exc}"
        if not isinstance(parsed_att, list):
            return None, None, "--review-attached-files-json must decode to a JSON array"
        rev_att_list = [x for x in parsed_att if isinstance(x, dict)]

    return rev_obj, rev_att_list, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Modeling v2 checker (check / write-ledger / verify-done)."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check", help="Run C01-C14 checks and write verification artifacts")
    p_chk.add_argument("--workspace", required=True)
    p_chk.add_argument("--ticker", required=True)
    p_chk.add_argument("--research-dir", required=True)
    p_chk.add_argument("--candidate", required=True)
    p_chk.add_argument("--baseline", default=None)
    p_chk.add_argument("--fingerprint", default=None)
    p_chk.add_argument("--coord-map", default=None)
    p_chk.add_argument("--run-id", default=None)
    p_chk.add_argument("--manual", action="store_true", help="Pure manual run: write run_id=null without reading .progress.json or existing ledger")
    p_chk.add_argument("--progress-path", default=None)
    p_chk.add_argument("--workflow", default="company-model")
    p_chk.add_argument("--mode", default=None, choices=["build", "update", "auto"])
    p_chk.add_argument("--fix-round", type=int, default=0)
    p_chk.add_argument("--kind", default="modeling", choices=["modeling", "report_revision"])
    p_chk.add_argument("--append-revision", action="store_true")
    p_chk.add_argument("--failed-stages", default="")
    p_chk.add_argument("--enabled-stages", default="")
    p_chk.add_argument("--user-request", default=None)
    p_chk.add_argument(
        "--extract-single",
        action="store_true",
        help="Single-company extraction from a multi-company baseline (target is --ticker)",
    )
    p_chk.add_argument("--summary", action="store_true")

    p_wl = sub.add_parser("write-ledger", help="Write fallback ledger & remaining-issues.md when reports were never generated")
    p_wl.add_argument("--workspace", required=True)
    p_wl.add_argument("--ticker", required=True)
    p_wl.add_argument("--research-dir", required=True)
    p_wl.add_argument("--candidate", required=True)
    p_wl.add_argument("--kind", default="modeling", choices=["modeling", "report_revision"])
    p_wl.add_argument("--failed-stages", required=True)
    p_wl.add_argument("--enabled-stages", default="")
    p_wl.add_argument("--run-id", default=None)
    p_wl.add_argument("--manual", action="store_true", help="Pure manual run: write run_id=null without reading .progress.json or existing ledger")
    p_wl.add_argument("--progress-path", default=None)
    p_wl.add_argument("--workflow", default="company-model")
    p_wl.add_argument("--mode", default=None, choices=["build", "update", "auto"])
    p_wl.add_argument("--baseline", default=None)
    p_wl.add_argument("--fix-rounds", type=int, default=None)
    p_wl.add_argument("--reason", default=None)
    p_wl.add_argument("--review-json", default=None, help="JSON string or file path for model-reviewer verdict")
    p_wl.add_argument("--review-mode", default=None)
    p_wl.add_argument("--review-note", default=None)
    p_wl.add_argument("--modeling-model", default=None)
    p_wl.add_argument("--reviewer-model", default=None)
    p_wl.add_argument("--review-attached-files-json", default=None)

    p_p1 = sub.add_parser("update-p1", help="Update terminal ledger with P1 audit and independent review results")
    p_p1.add_argument("--workspace", required=True)
    p_p1.add_argument("--ticker", required=True)
    p_p1.add_argument("--research-dir", required=True)
    p_p1.add_argument("--candidate", required=True)
    p_p1.add_argument("--enabled-stages", default="check,consensus,audit,review")
    p_p1.add_argument("--audit-failed", action="store_true")
    p_p1.add_argument("--audit-reused-sha", default=None)
    p_p1.add_argument("--review-json", default=None, help="JSON string or file path for model-reviewer verdict")
    p_p1.add_argument("--review-failed", action="store_true")
    p_p1.add_argument("--review-mode", default=None)
    p_p1.add_argument("--review-note", default=None)
    p_p1.add_argument("--modeling-model", default=None)
    p_p1.add_argument("--reviewer-model", default=None)
    p_p1.add_argument("--review-attached-files-json", default=None)
    p_p1.add_argument("--run-id", default=None)

    p_ht = sub.add_parser("check-hist-touched", help="Directly compare historical column cell values against predecessor candidate and check audit reuse eligibility")
    p_ht.add_argument("--candidate", required=True)
    p_ht.add_argument("--coord-map", default=None)
    p_ht.add_argument("--prev-candidate", default=None)
    p_ht.add_argument("--workspace", default=".")
    p_ht.add_argument("--ticker", default="")
    p_ht.add_argument("--research-dir", default=None)
    p_ht.add_argument("--expected-candidate-sha", default=None)

    p_sh = sub.add_parser("check-sheets", help="Independently verify required worksheets directly on candidate .xlsx")
    p_sh.add_argument("--candidate", required=True)
    p_sh.add_argument("--workflow", default="full-coverage")
    p_sh.add_argument("--mode", default="update", choices=["build", "update", "auto"])

    p_vd = sub.add_parser("verify-done", help="Verify terminal ledger, model readability, and evidence closure")
    p_vd.add_argument("--workspace", required=True)
    p_vd.add_argument("--ticker", required=True)
    p_vd.add_argument("--research-dir", required=True)
    p_vd.add_argument("--expected-run-id", default=None)
    p_vd.add_argument("--expected-workflow", default=None)
    p_vd.add_argument("--expected-mode", default=None, choices=["build", "update"])
    p_vd.add_argument("--manual", action="store_true")

    args = parser.parse_args(argv)

    if args.cmd == "check":
        f_list = [s.strip() for s in args.failed_stages.split(",") if s.strip()]
        en_list = [s.strip() for s in args.enabled_stages.split(",") if s.strip()] or None
        try:
            res = write_check_and_ledger(
                workspace_dir=args.workspace,
                ticker=args.ticker,
                research_dir=args.research_dir,
                candidate_path=args.candidate,
                baseline_path=args.baseline,
                fingerprint_path=args.fingerprint,
                coord_map_path=args.coord_map,
                run_id=args.run_id,
                progress_path=args.progress_path,
                workflow=args.workflow,
                mode=args.mode,
                fix_round=args.fix_round,
                kind=args.kind,
                append_revision=args.append_revision,
                failed_stages=f_list,
                manual=args.manual,
                enabled_stages=en_list,
                user_request=args.user_request,
                extract_single=bool(args.extract_single),
            )
        except ValueError as exc:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
        if args.summary:
            print(res["summary_10lines"])
        else:
            out = {k: v for k, v in res.items() if k not in ("ledger",)}
            print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if res["readable"] else 1

    if args.cmd == "update-p1":
        en_list = [s.strip() for s in args.enabled_stages.split(",") if s.strip()] or None
        rev_obj, rev_att_list, rev_err = _parse_cli_review_json_args(
            args.review_json,
            args.review_attached_files_json,
        )
        if rev_err is not None:
            print(json.dumps({"status": "error", "message": rev_err}, ensure_ascii=False), file=sys.stderr)
            return 1
        try:
            res = update_p1_ledger(
                workspace_dir=args.workspace,
                ticker=args.ticker,
                research_dir=args.research_dir,
                candidate_path=args.candidate,
                enabled_stages=en_list,
                audit_failed=args.audit_failed,
                audit_reused_sha=args.audit_reused_sha,
                review_result=rev_obj,
                review_failed=args.review_failed,
                review_mode=args.review_mode,
                review_note=args.review_note,
                modeling_model=args.modeling_model,
                reviewer_model=args.reviewer_model,
                review_attached_files=rev_att_list,
                run_id=args.run_id,
            )
        except (ValueError, OSError) as exc:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
        out = {k: v for k, v in res.items() if k not in ("ledger", "audit_missing_evidence_items")}
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "check-hist-touched":
        ws_ht = Path(args.workspace).expanduser().resolve()
        cand_ht = Path(args.candidate).expanduser()
        if not cand_ht.is_absolute():
            cand_ht = (ws_ht / cand_ht).resolve()
        can_reuse = False
        prior_audit_sha = None
        pred_model_sha = None
        reuse_reason = None
        prev_cand_ht: Path | None = None
        if args.prev_candidate:
            raw_prev = Path(args.prev_candidate).expanduser()
            prev_cand_ht = raw_prev.resolve() if raw_prev.is_absolute() else (ws_ht / raw_prev).resolve()

        pred: dict[str, Any] = {"valid": False, "reason": "research_dir_not_provided"}
        dump_p: Path | None = None
        if args.research_dir:
            raw_rd = Path(args.research_dir).expanduser()
            rd_ht = raw_rd.resolve() if raw_rd.is_absolute() else (ws_ht / raw_rd).resolve()
            dump_p = rd_ht / "model_dump"
            ldg = _load_existing_ledger(dump_p / "model-verification.json")
            cur_idx = None
            if isinstance(ldg, dict) and isinstance(ldg.get("rounds"), list) and ldg["rounds"]:
                cand_sha_live = (
                    model_fingerprint.file_sha256(cand_ht).lower()
                    if cand_ht.is_file()
                    else ""
                )
                last_r = ldg["rounds"][-1]
                if isinstance(last_r, dict) and str(last_r.get("model_sha256") or "").lower() == cand_sha_live:
                    cur_idx = len(ldg["rounds"]) - 1
            pred = _direct_predecessor_audit_info(ldg, current_round_index=cur_idx)
            if pred.get("valid") and prev_cand_ht is None and pred.get("predecessor_candidate_path"):
                prev_cand_ht = _resolve_ws_path(ws_ht, pred.get("predecessor_candidate_path"))

        if prev_cand_ht is not None:
            cmp_ht = _compare_adjacent_historical_cells(
                prev_cand_ht,
                cand_ht,
                ticker=args.ticker,
                expected_prev_sha=pred.get("predecessor_model_sha256") if pred.get("valid") else None,
                expected_cur_sha=args.expected_candidate_sha,
            )
            hist_info = {
                "ok": bool(cmp_ht.get("ok")),
                "touched_historical": bool(cmp_ht.get("historical_changed")),
                "cells": list(cmp_ht.get("changed_cells") or []),
                "unrecognized_columns": list(cmp_ht.get("unrecognized_columns") or []),
                "reason": cmp_ht.get("reason"),
            }
        elif args.coord_map:
            hist_info = _inspect_coord_map_historical_edits(
                cand_ht,
                Path(args.coord_map),
                ticker=args.ticker,
                expected_candidate_sha=args.expected_candidate_sha,
            )
        else:
            hist_info = {
                "ok": False,
                "touched_historical": True,
                "cells": ["<prev_candidate_missing>"],
                "unrecognized_columns": [],
                "reason": "prev_candidate_missing",
            }

        reuse_reason = hist_info.get("reason")
        if dump_p is not None:
            if pred.get("valid"):
                prior_audit_sha = pred["evidence_model_sha256"]
                pred_model_sha = pred["predecessor_model_sha256"]
                disk_aud = _validate_audit_report_on_disk(dump_p, expected_sha=prior_audit_sha)
                if (
                    hist_info.get("ok")
                    and not hist_info.get("touched_historical")
                    and disk_aud.get("ok")
                    and disk_aud.get("counts") is not None
                ):
                    can_reuse = True
                elif not disk_aud.get("ok"):
                    reuse_reason = "; ".join(disk_aud.get("errors") or ["prior_audit_disk_invalid"])
            else:
                reuse_reason = str(pred.get("reason") or "predecessor_invalid")
        out_ht = {
            **hist_info,
            "can_reuse_audit": can_reuse,
            "prior_audit_sha": prior_audit_sha,
            "predecessor_model_sha256": pred_model_sha,
            "reuse_reason": reuse_reason,
        }
        print(json.dumps(out_ht, ensure_ascii=False))
        return 0

    if args.cmd == "write-ledger":
        f_list = [s.strip() for s in args.failed_stages.split(",") if s.strip()]
        en_list = [s.strip() for s in args.enabled_stages.split(",") if s.strip()] or None
        wl_rev_obj, wl_att_list, wl_rev_err = _parse_cli_review_json_args(
            args.review_json,
            args.review_attached_files_json,
        )
        if wl_rev_err is not None:
            print(json.dumps({"status": "error", "message": wl_rev_err}, ensure_ascii=False), file=sys.stderr)
            return 1
        try:
            res = write_fallback_ledger(
                workspace_dir=args.workspace,
                ticker=args.ticker,
                research_dir=args.research_dir,
                candidate_path=args.candidate,
                kind=args.kind,
                failed_stages=f_list,
                run_id=args.run_id,
                progress_path=args.progress_path,
                workflow=args.workflow,
                mode=args.mode,
                baseline_path=args.baseline,
                fix_rounds=args.fix_rounds,
                reason=args.reason,
                manual=args.manual,
                enabled_stages=en_list,
                review_result=wl_rev_obj,
                review_mode=args.review_mode,
                review_note=args.review_note,
                modeling_model=args.modeling_model,
                reviewer_model=args.reviewer_model,
                review_attached_files=wl_att_list,
            )
        except (ValueError, OSError) as exc:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
        out = {k: v for k, v in res.items() if k != "ledger"}
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if res["final_status"] != "failed_unusable" else 1

    if args.cmd == "check-sheets":
        res = check_required_sheets(
            candidate_path=args.candidate,
            workflow=args.workflow,
            mode=args.mode,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["readable"] else 1

    if args.cmd == "verify-done":
        res = verify_done(
            workspace_dir=args.workspace,
            ticker=args.ticker,
            research_dir=args.research_dir,
            expected_run_id=args.expected_run_id,
            expected_workflow=args.expected_workflow,
            expected_mode=args.expected_mode,
            manual=args.manual,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["ok"] else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
