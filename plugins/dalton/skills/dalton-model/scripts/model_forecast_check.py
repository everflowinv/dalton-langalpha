#!/usr/bin/env python3
"""Forecast-vs-actual check for the house model (`model_forecast_check.py`).

``check``: after an earnings update fills in a newly disclosed quarter, compare
what the previous model version forecast for that quarter with the actual
value now in the new model. The rows are the previous version's ``key_outputs``
for that period plus ``drivers.json`` drivers whose ``sensitivity.model_ref``
cell is tagged with that period. Only cells this round's update filled with
reported actuals count: the run's ``coord_map.json`` (written by
``model_edit.py`` for this baseline and candidate) lists them
(``rollover_actual_cells`` / ``recast_actual_cells``) and maps the previous
version's coordinates through inserted or deleted rows and columns. A
registered key output that is a formula in a column this run rolled to actuals
(``rollover_actual_cols``) also counts (a total or EPS derived from the actuals), unless its row is still
in ``data/actuals/<ticker>/mapping.json`` ``pending_cells``; without that file
only directly written cells count. Without a matching ``coord_map.json`` there
is nothing to count and the check is skipped.

The forecast is the cached value in the previous model file (the registered
``value`` when the cache is empty, except for percentages, whose registered
scale is ambiguous); the actual is the cached value of the mapped cell in the
new model. Percentages are read in percent (0.20 -> 20) when the cell is
percent-formatted or the row stores them as fractions (decided as the actuals
autofill does), and their deviations are reported in percentage points. When the previous version has a
``consensus-diff.json`` bound to its file, that report's basis-aligned
consensus value for the same cell is listed too, with who came closer.

Writes ``<research-dir>/model_dump/forecast-vs-actual.json`` and ``.md``. The
JSON carries ``prior_forecast_check``, ready to copy into the new version's
record in ``data/models.json``, with the period, baseline and new model it was
made for. Every run first removes an older report from that directory, so a
skipped or failed run leaves none behind.

``summary``: hit rate across workspaces for the monthly review: over each
company's last N checked quarters, how often the house model was closer to the
actual than consensus, and how often it called the side of consensus right.

Both commands only read workspace files (``check`` also writes its two report
files) and always exit 0 with a JSON result on stdout.

Usage:
    python3 .agents/skills/dalton-model/scripts/model_forecast_check.py check \
        --workspace-dir . --model <新模型> --research-dir <R> [--period 3Q26] \
        [--baseline <上一版模型>] [--coord-map <R>/model_dump/coord_map.json]
    python3 .agents/skills/dalton-model/scripts/model_forecast_check.py summary \
        --workspace-dir ../ABC --workspace-dir ../XYZ [--quarters 4] [--md]

Without ``--period`` the quarter after the previous version's
``actuals_through`` is used. ``--model`` and ``--baseline`` are relative to the
workspace; ``--research-dir`` and ``--coord-map`` to the current directory.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import model_status

_REL_TOL = 1e-9
_REPORT_NAMES = ("forecast-vs-actual.json", "forecast-vs-actual.md")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _num(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, int | float):
        return None
    return float(val) if math.isfinite(val) else None


def _split_cell(ref: Any) -> tuple[str, str] | None:
    """``"Model!F12"`` / ``"'P&L'!$F$12"`` -> ``("Model", "F12")``."""
    text = str(ref or "").strip()
    if "!" not in text:
        return None
    sheet, coord = text.rsplit("!", 1)
    sheet = sheet.strip()
    if len(sheet) >= 2 and sheet[0] == sheet[-1] == "'":
        sheet = sheet[1:-1].replace("''", "'")
    coord = coord.replace("$", "").strip().upper()
    return (sheet, coord) if sheet and coord else None


def _cell_key(ref: Any) -> tuple[str, str] | None:
    parts = _split_cell(ref)
    return (parts[0].lower(), parts[1]) if parts else None


def _read_cells(
    path: Path, cells: list[tuple[str, str]]
) -> dict[tuple[str, str], tuple[float | None, bool]]:
    """``(sheet_lower, coord) -> (cached number or None, percent-formatted)``."""
    import openpyxl  # lazy: only needed when there is something to compare

    out: dict[tuple[str, str], tuple[float | None, bool]] = {}
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheets = {name.lower(): name for name in wb.sheetnames}
        for key in cells:
            value, is_pct = None, False
            if key[0] in sheets:
                try:
                    cell = wb[sheets[key[0]]][key[1]]
                    value = _num(cell.value)
                    is_pct = _is_percent_format(getattr(cell, "number_format", ""))
                except Exception:  # noqa: BLE001 - one bad coordinate skips one row
                    value = None
            out[key] = (value, is_pct)
    finally:
        wb.close()
    return out


def _formula_cells(path: Path, cells: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """The subset of *cells* (``(sheet_lower, coord)``) that hold a formula."""
    import openpyxl

    out: set[tuple[str, str]] = set()
    wb = openpyxl.load_workbook(path, read_only=True)
    try:
        sheets = {name.lower(): name for name in wb.sheetnames}
        for key in cells:
            if key[0] not in sheets:
                continue
            try:
                value = wb[sheets[key[0]]][key[1]].value
            except Exception:  # noqa: BLE001 - one bad coordinate skips one row
                value = None
            if isinstance(value, str) and value.startswith("="):
                out.add(key)
    finally:
        wb.close()
    return out


def _mapping_doc(ws: Path, cm: dict[str, Any]) -> dict[str, Any] | None:
    """``data/actuals/<ticker>/mapping.json`` (the autofill line mapping), if readable."""
    ticker = str(cm.get("ticker") or "").strip().upper()
    if not ticker:
        return None
    doc, err = model_status._read_json(
        ws / "data" / "actuals" / ticker / "mapping.json"
    )
    return doc if not err and isinstance(doc, dict) else None


def _pending_rows(
    doc: dict[str, Any] | None, map_coord: Any
) -> set[tuple[str, int]] | None:
    """``(sheet_lower, row)`` in new coordinates still waiting for actuals.

    ``pending_cells`` is settled against the delivered model at the end of a run,
    so during this run it is in the previous version's coordinates; *map_coord*
    moves it through this run's row and column edits. ``None`` without a mapping file.
    """
    if doc is None:
        return None
    rows: set[tuple[str, int]] = set()
    for ref in doc.get("pending_cells") or []:
        key = _cell_key(ref)
        new_coord = map_coord(key) if key else None
        if new_coord:
            rows.add((key[0], _col_row(new_coord)[1]))  # type: ignore[index]
    return rows


def _percent_storage(prior_path: Path, ticker: str, doc: dict[str, Any] | None) -> Any:
    """Per-row ``fraction`` / ``points`` storage for percentage rows, as the autofill decides it.

    Same precedence as the autofill: the row's ``percent_storage`` in ``mapping.json``
    ``rows`` (matched by sheet and ``row_hint``, the previous version's row), then the
    row inferred from the model, then ``model_basis.percent_storage``.
    """
    cache: dict[str, Any] = {}

    def storage(sheet_lower: str, row: int) -> str:
        import model_actuals_autofill as autofill
        import model_basis
        import model_fingerprint

        if "fp" not in cache:
            basis = (doc or {}).get("model_basis")
            cache["default"] = (
                model_basis.normalize_percent_storage(
                    basis.get("percent_storage") if isinstance(basis, dict) else None
                )
                or "fraction"
            )
            fp = model_fingerprint.build_fingerprint(prior_path, ticker=ticker or None)
            cache["fp"] = {
                str(k).lower(): v for k, v in (fp.get("sheets") or {}).items()
            }
        inferred = cache["default"]
        sh = cache["fp"].get(sheet_lower)
        if isinstance(sh, dict):
            fye = int((sh.get("period_axis") or {}).get("fiscal_year_end_month") or 12)
            actual_cols = [
                c
                for c in autofill._extract_sheet_columns(sh, fye)
                if not c["is_forecast"]
            ]
            rmeta = (sh.get("line_item_map") or {}).get(str(row)) or {}
            inferred = autofill._infer_row_percent_storage(
                rmeta, row, actual_cols, sh.get("cells") or {}, cache["default"]
            )
        _, _, pct_storage, _ = autofill._compute_row_conversion_params(
            row_rec={
                "value_kind": "percent",
                "percent_storage": _declared_percent_storage(doc, sheet_lower, row),
            },
            sheet_scale=None,
            doc_percent_storage=inferred,
        )
        return pct_storage

    return storage


def _col_row(coord: str) -> tuple[str, int]:
    col = "".join(ch for ch in coord if ch.isalpha())
    return col, int(coord[len(col) :])


def _is_percent_format(fmt: Any) -> bool:
    """Excel scales by 100 only for an unquoted, unescaped ``%`` (``0.0"%"`` is a literal)."""
    text = re.sub(r'"[^"]*"|\\.', "", str(fmt or ""))
    return "%" in text


def _declared_percent_storage(
    doc: dict[str, Any] | None, sheet_lower: str, row: int
) -> str | None:
    """The row's ``percent_storage`` in ``mapping.json`` ``rows`` (matched by sheet and
    ``row_hint``, the previous version's row), normalized; ``None`` when not declared."""
    import model_basis

    raw = next(
        (
            r.get("percent_storage")
            for r in (doc or {}).get("rows") or []
            if isinstance(r, dict)
            and str(r.get("sheet") or "").lower() == sheet_lower
            and r.get("row_hint") == row
        ),
        None,
    )
    return model_basis.normalize_percent_storage(raw)


def _ws_path(path: str | Path, ws: Path) -> Path:
    p = Path(path).expanduser()
    return (p if p.is_absolute() else ws / p).resolve()


def _rel(p: Path, ws: Path) -> str:
    try:
        return p.relative_to(ws).as_posix()
    except ValueError:
        return p.as_posix()


def _same_period(raw: Any, key: tuple[int, int, bool]) -> bool:
    return model_status.parse_period(raw) == key


def _next_quarter(raw: Any) -> tuple[int, int, bool] | None:
    key = model_status.parse_period(raw)
    if key is None or key[2]:
        return None
    fy, q, _ = key
    return (fy, q + 1, False) if q < 4 else (fy + 1, 1, False)


def _closer(forecast: float, consensus: float, actual: float) -> str:
    h, c = abs(forecast - actual), abs(consensus - actual)
    if abs(h - c) <= _REL_TOL * max(1.0, abs(actual)):
        return "tie"
    return "house" if h < c else "consensus"


def _pct(dev: float, actual: float) -> float | None:
    return round(dev / abs(actual) * 100, 2) if actual else None


def _load_coord_map(path: Path, prior_sha: str, new_sha: str) -> dict[str, Any] | None:
    """The run's coord map when it was made for this baseline and this candidate."""
    doc, err = model_status._read_json(path)
    if err or not isinstance(doc, dict):
        return None
    if str(doc.get("baseline_sha256") or "").lower() != prior_sha:
        return None
    if str(doc.get("candidate_sha256") or "").lower() != new_sha:
        return None
    return doc


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def _skipped(reason: str) -> dict[str, Any]:
    return {"status": "skipped", "reason": reason}


def build_check(
    workspace_dir: str | Path,
    *,
    model: str | Path,
    period: str | None = None,
    research_dir: str | Path | None = None,
    baseline: str | Path | None = None,
    coord_map: str | Path | None = None,
) -> dict[str, Any]:
    ws = Path(workspace_dir).expanduser().resolve()
    dump = (
        Path(research_dir).expanduser().resolve() / "model_dump"
        if research_dir
        else None
    )
    cm_path = Path(coord_map).expanduser().resolve() if coord_map else None
    if cm_path is None and dump is not None:
        cm_path = dump / "coord_map.json"
    if dump is not None:
        # A report from an earlier run in this directory must never outlive this one.
        for name in _REPORT_NAMES:
            (dump / name).unlink(missing_ok=True)
    result = _compute_check(
        ws, model=model, period=period, baseline=baseline, cm_path=cm_path
    )
    if dump is None:
        return result
    if result["status"] != "ok":
        return result
    dump.mkdir(parents=True, exist_ok=True)
    (dump / _REPORT_NAMES[0]).write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (dump / _REPORT_NAMES[1]).write_text(render_check_md(result), encoding="utf-8")
    result["files"] = [(dump / name).as_posix() for name in _REPORT_NAMES]
    return result


def _compute_check(
    ws: Path,
    *,
    model: str | Path,
    period: str | None,
    baseline: str | Path | None,
    cm_path: Path | None,
) -> dict[str, Any]:
    registry, err = model_status._read_json(ws / "data" / "models.json")
    versions = registry.get("versions") if isinstance(registry, dict) else None
    if err or not isinstance(versions, list):
        return _skipped("没有可读的模型登记（首次建模），跳过对账")
    versions = [v for v in versions if isinstance(v, dict)]
    if baseline:
        base_rel = _rel(_ws_path(baseline, ws), ws)
        prior = next((v for v in reversed(versions) if v.get("path") == base_rel), None)
    else:
        cur = str(registry.get("current") or "")
        prior = next((v for v in versions if v.get("id") == cur), None)
    if prior is None:
        return _skipped("模型登记里没有上一版（首次建模或起点模型未登记），跳过对账")

    if period:
        key = model_status.parse_period(period)
        if key is None:
            return _skipped(f"无法识别期间 {period!r}，跳过对账")
    else:
        key = _next_quarter((prior.get("actuals_through") or {}).get("period"))
        if key is None:
            return _skipped("没有给出期间，上一版也没有登记实际值期间，跳过对账")
    label = model_status.period_label(key)

    prior_path = ws / str(prior.get("path") or "")
    new_path = _ws_path(model, ws)
    if not prior_path.is_file() or not new_path.is_file():
        return _skipped("上一版或新版模型文件不存在，跳过对账")

    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(ref: Any, **fields: Any) -> None:
        ck = _cell_key(ref)
        if ck is not None and ck not in seen:
            seen.add(ck)
            rows.append({"cell": ref, "old": ck, **fields})

    for ko in prior.get("key_outputs") or []:
        if isinstance(ko, dict) and _same_period(ko.get("period"), key):
            _add(
                ko.get("cell"),
                name=str(ko.get("name") or ko.get("cell")),
                kind=ko.get("kind") or "output",
                key_output=True,
                unit=ko.get("unit"),
                registered=_num(ko.get("value")),
            )
    drivers_doc, _ = model_status._read_json(ws / "data" / "drivers.json")
    drivers = drivers_doc.get("drivers") if isinstance(drivers_doc, dict) else None
    for drv in drivers if isinstance(drivers, list) else []:
        sens = drv.get("sensitivity") if isinstance(drv, dict) else None
        ref = sens.get("model_ref") if isinstance(sens, dict) else None
        if isinstance(ref, dict) and _same_period(ref.get("period"), key):
            _add(
                ref.get("cell"),
                name=str(drv.get("name") or ref.get("cell")),
                kind="driver",
                key_output=False,
                unit=None,
                registered=None,
            )
    if not rows:
        return _skipped(
            f"上一版 {prior.get('id')} 没有登记 {label} 的关键输出或驱动单元格，跳过对账"
        )

    prior_sha = model_status._file_sha256(prior_path)
    new_sha = model_status._file_sha256(new_path)
    cm = _load_coord_map(cm_path, prior_sha, new_sha) if cm_path else None
    if cm is None:
        return _skipped(
            "没有与这两版模型对应的本轮实际值填充记录（coord_map.json），无法确认哪些单元格是实际值，跳过对账"
        )

    import model_edit  # lazy: coordinate mapping through this run's structural edits

    # Sheet names compare case-insensitively.
    cm_lower = {
        "ops": [
            {**op, "sheet": str(op.get("sheet") or "").lower()}
            for op in cm.get("ops") or []
            if isinstance(op, dict)
        ]
    }
    filled: set[tuple[str, str]] = set()
    for field in ("rollover_actual_cells", "recast_actual_cells"):
        cells = cm.get(field)
        for sheet, coords in cells.items() if isinstance(cells, dict) else []:
            filled.update((str(sheet).lower(), str(c).upper()) for c in coords or [])

    def _map(key: tuple[str, str]) -> str | None:
        try:
            return model_edit.map_coord_str(cm_lower, key[0], key[1])
        except Exception:  # noqa: BLE001 - one bad coordinate skips one row
            return None

    # Columns this run rolled to actuals; recast cells alone do not roll a column.
    declared = cm.get("rollover_actual_cols")
    if isinstance(declared, dict):
        rolled_cols = {
            (str(sh).lower(), str(c).upper())
            for sh, cols in declared.items()
            for c in cols or []
        }
    else:
        rollover = cm.get("rollover_actual_cells")
        rolled_cols = {
            (str(sh).lower(), _col_row(str(c).upper())[0])
            for sh, coords in (rollover.items() if isinstance(rollover, dict) else [])
            for c in coords or []
        }
    mapping = _mapping_doc(ws, cm)
    pending = _pending_rows(mapping, _map)
    kept: list[dict[str, Any]] = []
    derived: list[dict[str, Any]] = []
    for r in rows:
        new_coord = _map(r["old"])
        if new_coord is None:
            continue  # row or column deleted this round
        r["new"] = (r["old"][0], new_coord.upper())
        sheet_name = _split_cell(r["cell"])[0]  # type: ignore[index]
        r["new_cell"] = f"{sheet_name}!{r['new'][1]}"
        if r["new"] in filled:
            kept.append(r)
            continue
        col, row_num = _col_row(r["new"][1])
        if (
            r["key_output"]
            and pending is not None
            and (r["new"][0], col) in rolled_cols
            and (r["new"][0], row_num) not in pending
        ):
            derived.append(r)
    if derived:
        formulas = _formula_cells(new_path, [r["new"] for r in derived])
        kept_ids = {id(r) for r in kept} | {
            id(r) for r in derived if r["new"] in formulas
        }
        kept = [r for r in rows if id(r) in kept_ids]
    if not kept:
        return _skipped(f"{label} 的关键单元格本轮都没有填入实际值，跳过对账")

    before = _read_cells(prior_path, [r["old"] for r in kept])
    after = _read_cells(new_path, [r["new"] for r in kept])

    consensus: dict[tuple[str, str], float] = {}
    found = model_status._diff_report(ws, prior_sha, str(prior.get("path") or ""), None)
    for item in (found[1].get("items") or []) if found else []:
        if (
            not isinstance(item, dict)
            or item.get("basis_aligned") is False
            or item.get("status") == "missing_evidence"
            or not _same_period(item.get("period"), key)
        ):
            continue
        ck = _cell_key(item.get("house_cell"))
        val = _num(item.get("consensus"))
        if ck and val is not None:
            consensus.setdefault(ck, val)

    storage = _percent_storage(prior_path, str(cm.get("ticker") or ""), mapping)
    items: list[dict[str, Any]] = []
    for r in kept:
        f_raw, f_pct = before[r["old"]]
        a_raw, a_pct = after[r["new"]]
        is_pct = f_pct or a_pct or r["unit"] == "pct"
        # Percentages are compared in percent: a `%` cell or a row stored as a fraction is x100.
        # A row's declared storage decides; otherwise a percent number format, then
        # the autofill's inference and default.
        old_row = _col_row(r["old"][1])[1]
        declared = _declared_percent_storage(mapping, r["old"][0], old_row)
        if declared is not None:
            is_pct = True
            as_fraction = declared == "fraction"
        else:
            as_fraction = (f_pct or a_pct) or (
                is_pct and storage(r["old"][0], old_row) == "fraction"
            )
        scale = 100.0 if as_fraction else 1.0
        if f_raw is not None:
            forecast = f_raw * scale
        elif not is_pct:
            forecast = r["registered"]
        else:
            forecast = None  # a registered percentage's scale is ambiguous
        if forecast is None or a_raw is None:
            continue
        actual = a_raw * scale
        cons = consensus.get(r["old"])
        if cons is not None:
            cons *= scale  # the diff report reads the same cell in the model's storage
        house_dev = actual - forecast
        cons_dev = None if cons is None else actual - cons
        items.append(
            {
                "name": r["name"],
                "cell": r["new_cell"],
                "prior_cell": r["cell"],
                "kind": r["kind"],
                "unit": "pct" if is_pct else r["unit"],
                "forecast": forecast,
                "consensus": cons,
                "actual": actual,
                "house_dev": house_dev,
                "house_dev_pct": None if is_pct else _pct(house_dev, actual),
                "consensus_dev": cons_dev,
                "consensus_dev_pct": None
                if is_pct or cons_dev is None
                else _pct(cons_dev, actual),
                "closer": None if cons is None else _closer(forecast, cons, actual),
                "error_cause": None,
            }
        )
    if not items:
        return _skipped(f"{label} 的关键单元格在两版模型里都没有可比的数值，跳过对账")

    check = {
        "period": label,
        "prior_version": prior.get("id"),
        "items": [
            {
                k: it[k]
                for k in ("name", "forecast", "consensus", "actual", "unit", "closer")
                if it[k] is not None
            }
            for it in items
        ],
    }
    return {
        "status": "ok",
        "period": label,
        "prior_version": prior.get("id"),
        "prior_created_at": prior.get("created_at"),
        "prior_path": prior.get("path"),
        "prior_sha256": prior_sha,
        "new_model": _rel(new_path, ws),
        "new_model_sha256": new_sha,
        "consensus_report": found[0].relative_to(ws).as_posix() if found else None,
        "items": items,
        "prior_forecast_check": check,
    }


def _fmt(val: Any, unit: Any = None) -> str:
    if val is None:
        return "—"
    if unit == "pct":
        return f"{val:.1f}%"
    if isinstance(val, float):
        return f"{val:,.4g}" if abs(val) < 1000 else f"{val:,.0f}"
    return str(val)


def _fmt_dev(item: dict[str, Any], which: str) -> str:
    if item["unit"] == "pct":
        dev = item[f"{which}_dev"]
        return "—" if dev is None else f"{dev:+.1f}pp"
    pct = item[f"{which}_dev_pct"]
    return "—" if pct is None else f"{pct:+.1f}%"


_CLOSER_ZH = {"house": "本方", "consensus": "一致预期", "tie": "一样"}


def render_check_md(result: dict[str, Any]) -> str:
    created = model_status._short_date(result.get("prior_created_at")) or "—"
    lines = [
        f"# {result['period']} 模型预测对实际",
        "",
        (
            f"上一版：{result['prior_version']}（{created} 登记，{result['prior_path']}）；"
            f"实际值取自 {result['new_model']}；一致预期取自"
            f" {result['consensus_report'] or '（上一版没有差异报告，本列留空）'}。"
        ),
        "",
        "| 指标 | 单元格 | 上一版预测 | 一致预期 | 实际 | 本方偏差 | 一致预期偏差 | 谁更接近 | 错因 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for it in result["items"]:
        unit = f" {it['unit']}" if it.get("unit") and it["unit"] != "pct" else ""
        lines.append(
            f"| {it['name']}{unit} | {it['cell']} | {_fmt(it['forecast'], it['unit'])} "
            f"| {_fmt(it['consensus'], it['unit'])} | {_fmt(it['actual'], it['unit'])} "
            f"| {_fmt_dev(it, 'house')} | {_fmt_dev(it, 'consensus')} "
            f"| {_CLOSER_ZH.get(it['closer'] or '', '—')} | |"
        )
    lines += [
        "",
        (
            "偏差 =（实际 − 预测）÷ |实际|；百分比指标的偏差用百分点（pp）。"
            "错因一列由分析师填写：数据错、模型错、判断错、意外事件。"
        ),
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def build_summary(
    workspace_dirs: list[str | Path], *, quarters: int = 4
) -> dict[str, Any]:
    companies: list[dict[str, Any]] = []
    totals = {
        "items": 0,
        "with_consensus": 0,
        "house_closer": 0,
        "tie": 0,
        "side_calls": 0,
        "side_right": 0,
    }
    for raw in workspace_dirs:
        ws = Path(raw).expanduser().resolve()
        registry, _ = model_status._read_json(ws / "data" / "models.json")
        versions = registry.get("versions") if isinstance(registry, dict) else None
        by_period: dict[tuple[int, int, bool], dict[str, Any]] = {}
        for v in versions if isinstance(versions, list) else []:
            pfc = v.get("prior_forecast_check") if isinstance(v, dict) else None
            key = (
                model_status.parse_period(pfc.get("period"))
                if isinstance(pfc, dict)
                else None
            )
            if key is not None:
                by_period[key] = pfc  # versions are append-only: the later check wins
        recent = sorted(by_period)[-quarters:] if quarters > 0 else []
        stats = {k: 0 for k in totals}
        for key in recent:
            for it in by_period[key].get("items") or []:
                if not isinstance(it, dict):
                    continue
                f, c, a = (
                    _num(it.get("forecast")),
                    _num(it.get("consensus")),
                    _num(it.get("actual")),
                )
                if f is None or a is None:
                    continue
                stats["items"] += 1
                if c is None:
                    continue
                stats["with_consensus"] += 1
                closer = _closer(f, c, a)
                stats["house_closer"] += closer == "house"
                stats["tie"] += closer == "tie"
                if f != c and a != c:
                    stats["side_calls"] += 1
                    stats["side_right"] += (f > c) == (a > c)
        for k in totals:
            totals[k] += stats[k]
        companies.append(
            {
                "workspace": ws.name,
                "periods": [model_status.period_label(k) for k in recent],
                **stats,
                "house_closer_rate": _ratio(
                    stats["house_closer"], stats["with_consensus"]
                ),
                "side_right_rate": _ratio(stats["side_right"], stats["side_calls"]),
            }
        )
    return {
        "quarters": quarters,
        "companies": companies,
        "total": {
            **totals,
            "house_closer_rate": _ratio(
                totals["house_closer"], totals["with_consensus"]
            ),
            "side_right_rate": _ratio(totals["side_right"], totals["side_calls"]),
        },
    }


def render_summary_md(summary: dict[str, Any]) -> str:
    def rate(v: float | None) -> str:
        return "—" if v is None else f"{v * 100:.0f}%"

    lines = [
        f"模型关键驱动预测兑现度（各公司最近 {summary['quarters']} 个已对账季度）",
        "",
        "| 公司 | 季度 | 对账项 | 有一致预期 | 本方更接近 | 方向判断对 |",
        "|---|---|---|---|---|---|",
    ]
    for c in summary["companies"]:
        if not c["periods"]:
            lines.append(f"| {c['workspace']} | 暂无对账 | — | — | — | — |")
            continue
        lines.append(
            f"| {c['workspace']} | {'、'.join(c['periods'])} | {c['items']} | {c['with_consensus']} "
            f"| {c['house_closer']}（{rate(c['house_closer_rate'])}） | {c['side_right']}/{c['side_calls']}（{rate(c['side_right_rate'])}） |"
        )
    t = summary["total"]
    lines.append(
        f"| 合计 | — | {t['items']} | {t['with_consensus']} "
        f"| {t['house_closer']}（{rate(t['house_closer_rate'])}） | {t['side_right']}/{t['side_calls']}（{rate(t['side_right_rate'])}） |"
    )
    lines += [
        "",
        (
            "本方更接近：本方预测比一致预期更接近实际的项数占有一致预期项数的比例。"
            "方向判断对：本方高于（低于）一致预期、实际也高于（低于）一致预期的项数，占本方与一致预期不同、且实际不等于一致预期的项数的比例。"
        ),
    ]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="model_forecast_check.py",
        description="Previous model forecast vs actual for a newly disclosed quarter.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser(
        "check", help="Compare the previous version's forecast with the new actuals"
    )
    p_check.add_argument("--workspace-dir", default=".")
    p_check.add_argument(
        "--model", required=True, help="New model file (actuals filled in)"
    )
    p_check.add_argument(
        "--period",
        default=None,
        help="Newly disclosed quarter, e.g. 3Q26 (default: the quarter after the previous actuals_through)",
    )
    p_check.add_argument(
        "--coord-map",
        default=None,
        help="Default: <research-dir>/model_dump/coord_map.json",
    )
    p_check.add_argument(
        "--research-dir",
        default=None,
        help="Writes <R>/model_dump/forecast-vs-actual.{json,md}",
    )
    p_check.add_argument(
        "--baseline",
        default=None,
        help="Previous model file (default: the registered current version)",
    )
    p_sum = sub.add_parser("summary", help="Hit rate over each company's recent checks")
    p_sum.add_argument("--workspace-dir", action="append", required=True)
    p_sum.add_argument("--quarters", type=int, default=4)
    p_sum.add_argument(
        "--md", action="store_true", help="Markdown table instead of JSON"
    )
    args = parser.parse_args(argv)

    if args.command == "summary":
        try:
            summary = build_summary(args.workspace_dir, quarters=args.quarters)
        except Exception as exc:  # noqa: BLE001 - a statistics read never stops the caller's run
            summary = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
            args.md = False
        if args.md:
            sys.stdout.write(render_summary_md(summary))
        else:
            sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        return 0

    try:
        result = build_check(
            args.workspace_dir,
            model=args.model,
            period=args.period,
            research_dir=args.research_dir,
            baseline=args.baseline,
            coord_map=args.coord_map,
        )
    except Exception as exc:  # noqa: BLE001 - the check is advisory and never stops the update
        result = _skipped(f"对账出错（{type(exc).__name__}: {exc}），本次跳过")
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
