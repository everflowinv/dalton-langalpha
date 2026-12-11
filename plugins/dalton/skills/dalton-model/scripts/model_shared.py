#!/usr/bin/env python3
"""Read-only shared-assumption and reconciliation-pair check (`model_shared.py`).

Reads only files inside the workspace directory (``data/models.json``,
``data/agenda.json``, the registered ``.xlsx`` workbook's cached cell values,
and an optional ``--owners`` JSON snapshot saved from ``knowledge_read``).
Outputs JSON by default, or paste-ready Markdown with ``--md`` describing:

- ``owned``: current model version's ``key_outputs`` carrying ``shared_id``;
- ``inputs``: current version's ``shared_inputs`` enriched with
  ``pending_review``, ``cell_value``, and ``cell_matches``;
- ``pairs``: ``shared_inputs`` grouped by ``pair_id`` with side sums, diff,
  tolerance, and status (``tied`` / ``off`` / ``incomplete`` / ``stale``);
- ``owners_latest``: included when ``--owners`` is given, comparing each input's
  referenced registry version against the owner snapshot's latest valid version;
- ``hints``: plain-language Chinese summary lines.

Every input state (no model, no shared items, missing workbook, unreadable cell)
returns exit code 0 with explanatory ``hints``.

Usage:
    python3 .agents/skills/dalton-model/scripts/model_shared.py \
        --workspace . [--owners data/shared/owners.json] [--md]
"""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

# Read-only: keep the workspace free of __pycache__ side effects.
sys.dont_write_bytecode = True

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

_OPEN_STATUSES = ("open", "waiting_pm")
_OWNED_FIELDS = ("shared_id", "name", "value", "unit", "period", "basis", "cell", "kind")
DEFAULT_TOLERANCE_RATIO = Decimal("0.005")


# ---------------------------------------------------------------------------
# Small pure helpers (shared with model_status.py)
# ---------------------------------------------------------------------------


def _read_json(path: Path) -> tuple[Any, str | None]:
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:
        # Type only: the message can carry absolute paths, and hints are copied into reports.
        return None, type(exc).__name__


def _list_field(
    version: dict[str, Any], field: str, hints: list[str]
) -> list[dict[str, Any]]:
    """Entries of an optional list field; anything else is skipped with a hint."""
    raw = version.get(field)
    if raw is None:
        return []
    if not isinstance(raw, list):
        hints.append(
            f"当前版本 {version.get('id')} 的 {field} 不是列表，本次跳过这一项。"
        )
        return []
    return [x for x in raw if isinstance(x, dict)]


def _resolve_within_workspace(ws: Path, raw_path: str | Path) -> Path | None:
    """Resolve *raw_path* relative to *ws* and return it only if strictly inside *ws*."""
    text = str(raw_path or "").strip()
    if not text:
        return None
    candidate = Path(text).expanduser()
    resolved = (candidate if candidate.is_absolute() else ws / candidate).resolve()
    if resolved == ws:
        return None
    try:
        resolved.relative_to(ws)
    except ValueError:
        return None
    return resolved


def _finite_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, int | float):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _finite_decimal(val: Any) -> Decimal | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        return Decimal(str(val)) if math.isfinite(val) else None
    return None


def _decimal_to_json_number(val: Decimal | None) -> int | float | None:
    if val is None:
        return None
    if val == val.to_integral_value():
        return int(val)
    return float(val)


def _fmt_num(val: Decimal | int | float | None) -> str:
    if val is None:
        return "（无）"
    dec = val if isinstance(val, Decimal) else _finite_decimal(val)
    if dec is None:
        return "（无）"
    if dec == 0:
        return "0"
    if dec == dec.to_integral_value():
        return str(int(dec))
    if abs(dec) >= Decimal("0.000001"):
        text = f"{dec.quantize(Decimal('0.000001')):.6f}".rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text
    return format(dec.normalize(), "f")


# One cell only (no ranges); leading zeros in the row are dropped so B01 and B1 share a key.
_SINGLE_CELL_RE = re.compile(r"^([A-Z]{1,3})0*([1-9][0-9]*)$")


def _split_cell(ref: Any) -> tuple[str, str] | None:
    """``"Model!F12"`` / ``"'P&L'!$F$12"`` -> ``("Model", "F12")``."""
    text = str(ref or "").strip()
    if "!" not in text:
        return None
    sheet, coord = text.rsplit("!", 1)
    sheet = sheet.strip()
    if len(sheet) >= 2 and sheet[0] == sheet[-1] == "'":
        sheet = sheet[1:-1].replace("''", "'")
    match = _SINGLE_CELL_RE.match(coord.replace("$", "").strip().upper())
    if not sheet or not match:
        return None
    return sheet, f"{match.group(1)}{match.group(2)}"


def _cell_key(ref: Any) -> tuple[str, str] | None:
    parts = _split_cell(ref)
    return (parts[0].lower(), parts[1]) if parts else None


def _is_percent_format(fmt: Any) -> bool:
    """Excel scales by 100 only for an unquoted, unescaped ``%`` (``0.0"%"`` is a literal)."""
    text = re.sub(r'"[^"]*"|\\.', "", str(fmt or ""))
    return "%" in text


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
                    value = _finite_number(cell.value)
                    is_pct = _is_percent_format(getattr(cell, "number_format", ""))
                except Exception:  # noqa: BLE001 - one bad coordinate skips one row
                    value = None
            out[key] = (value, is_pct)
    finally:
        wb.close()
    return out


# ---------------------------------------------------------------------------
# Agenda matching & pair evaluation (reused by model_status.py)
# ---------------------------------------------------------------------------


def pending_review_keys(questions: Any) -> set[tuple[str, str]]:
    """``(workspace_id_lower, entry_id)`` of open model re-review agenda items."""
    keys: set[tuple[str, str]] = set()
    if not isinstance(questions, list):
        return keys
    for q in questions:
        if not isinstance(q, dict) or q.get("status") not in _OPEN_STATUSES:
            continue
        if q.get("origin") != "model":
            continue
        src = q.get("source_ref")
        if not isinstance(src, dict) or str(src.get("doc_key") or "").strip() != "models":
            continue
        ws_id = str(src.get("workspace_id") or "").strip().lower()
        entry_id = str(src.get("entry_id") or "").strip()
        if ws_id and entry_id:
            keys.add((ws_id, entry_id))
    return keys


def is_input_pending_review(
    item: dict[str, Any], pending_keys: set[tuple[str, str]]
) -> bool:
    ref = item.get("ref")
    if not isinstance(ref, dict):
        return False
    ws_id = str(ref.get("workspace_id") or "").strip().lower()
    entry_id = str(ref.get("entry_id") or "").strip()
    return bool(ws_id and entry_id and (ws_id, entry_id) in pending_keys)


def _assign_sides(
    group: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition items sharing a ``pair_id`` into ``(side_a, side_b, unassigned)``."""
    side_a: list[dict[str, Any]] = []
    side_b: list[dict[str, Any]] = []
    unassigned: list[dict[str, Any]] = []

    if len(group) == 2:
        s0 = group[0].get("side")
        s1 = group[1].get("side")
        if s0 is None and s1 is None:
            return [group[0]], [group[1]], []
        if s0 in ("a", "b") and s1 is None:
            return ([group[0]], [group[1]], []) if s0 == "a" else ([group[1]], [group[0]], [])
        if s1 in ("a", "b") and s0 is None:
            return ([group[1]], [group[0]], []) if s1 == "a" else ([group[0]], [group[1]], [])

    if len(group) == 1:
        s0 = group[0].get("side")
        if s0 in (None, "a"):
            return [group[0]], [], []
        if s0 == "b":
            return [], [group[0]], []
        return [], [], [group[0]]

    for item in group:
        side = item.get("side")
        if side == "a":
            side_a.append(item)
        elif side == "b":
            side_b.append(item)
        else:
            unassigned.append(item)
    return side_a, side_b, unassigned


def _side_sum(items: list[dict[str, Any]]) -> Decimal | None:
    if not items:
        return None
    total = Decimal(0)
    for item in items:
        val = _finite_decimal(item.get("own_value"))
        if val is None:
            return None
        total += val
    return total


def evaluate_pairs(inputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group ``inputs`` by ``pair_id`` and compute reconciliation status."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in inputs:
        pid = item.get("pair_id")
        if isinstance(pid, str) and pid.strip():
            grouped.setdefault(pid.strip(), []).append(item)

    pairs: list[dict[str, Any]] = []
    for pair_id, group in grouped.items():
        side_a, side_b, unassigned = _assign_sides(group)
        sum_a_dec = _side_sum(side_a)
        sum_b_dec = _side_sum(side_b)

        units = {
            str(item["unit"]).strip()
            for item in group
            if isinstance(item.get("unit"), str) and item["unit"].strip()
        }
        periods = {
            str(item["period"]).strip()
            for item in group
            if isinstance(item.get("period"), str) and item["period"].strip()
        }
        unit_mismatch = len(units) > 1
        period_mismatch = len(periods) > 1
        basis_mismatch = unit_mismatch or period_mismatch

        comparable = not unassigned and not basis_mismatch and sum_a_dec is not None and sum_b_dec is not None
        diff_dec = (sum_a_dec - sum_b_dec) if comparable else None
        abs_diff_dec = abs(diff_dec) if diff_dec is not None else None

        explicit_tols = [
            t
            for item in group
            if (t := _finite_decimal(item.get("tolerance"))) is not None and t >= 0
        ]
        if explicit_tols:
            tol_dec: Decimal | None = max(explicit_tols)
            tolerance_source = "explicit"
        elif comparable and sum_a_dec is not None and sum_b_dec is not None:
            tol_dec = max(abs(sum_a_dec), abs(sum_b_dec)) * DEFAULT_TOLERANCE_RATIO
            tolerance_source = "default_0.5pct"
        else:
            tol_dec = None
            tolerance_source = "default_0.5pct"

        any_pending = any(bool(item.get("pending_review")) for item in group)
        if not comparable:
            status = "incomplete"
        elif any_pending:
            status = "stale"
        elif tol_dec is not None and abs_diff_dec is not None and abs_diff_dec <= tol_dec:
            status = "tied"
        else:
            status = "off"

        entry: dict[str, Any] = {
            "pair_id": pair_id,
            "status": status,
            "side_a": side_a,
            "side_b": side_b,
            "sum_a": _decimal_to_json_number(sum_a_dec),
            "sum_b": _decimal_to_json_number(sum_b_dec),
            "diff": _decimal_to_json_number(diff_dec),
            "abs_diff": _decimal_to_json_number(abs_diff_dec),
            "tolerance": _decimal_to_json_number(tol_dec),
            "tolerance_source": tolerance_source,
            "unit": next(iter(units)) if len(units) == 1 else None,
            "period": next(iter(periods)) if len(periods) == 1 else None,
            "has_pending_review": any_pending,
        }
        if unit_mismatch:
            entry["unit_mismatch"] = True
        if period_mismatch:
            entry["period_mismatch"] = True
        if unassigned:
            entry["unassigned"] = unassigned
        pairs.append(entry)
    return pairs


def summarize_shared_inputs(
    shared_inputs: list[dict[str, Any]], agenda_questions: Any
) -> dict[str, int]:
    """Pure in-memory counts for ``model_status.py`` (no workbook I/O)."""
    p_keys = pending_review_keys(agenda_questions)
    enriched = [
        {**item, "pending_review": is_input_pending_review(item, p_keys)}
        for item in shared_inputs
        if isinstance(item, dict)
    ]
    pairs = evaluate_pairs(enriched)
    return {
        "inputs": len(enriched),
        "pending_review": sum(1 for item in enriched if item["pending_review"]),
        "pairs": len(pairs),
        "off": sum(1 for p in pairs if p["status"] == "off"),
        "stale": sum(1 for p in pairs if p["status"] == "stale"),
        "incomplete": sum(1 for p in pairs if p["status"] == "incomplete"),
    }


# ---------------------------------------------------------------------------
# Owners snapshot reader (--owners)
# ---------------------------------------------------------------------------


def _strict_int(val: Any) -> int | None:
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _current_version_from_doc(doc: Any) -> dict[str, Any] | None:
    """Return the version entry whose ``id`` matches ``doc['current']`` verbatim."""
    if not isinstance(doc, dict):
        return None
    cur_id = doc.get("current")
    versions = doc.get("versions")
    if not isinstance(cur_id, str) or not cur_id or not isinstance(versions, list):
        return None
    return next(
        (v for v in versions if isinstance(v, dict) and v.get("id") == cur_id),
        None,
    )


def _is_knowledge_read_models_payload(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("ok") is not True:
        return False
    if obj.get("doc") != "models":
        return False
    ws_id = obj.get("workspace_id")
    if not isinstance(ws_id, str) or not ws_id.strip():
        return False
    if _strict_int(obj.get("version")) is None:
        return False
    if not isinstance(obj.get("content"), dict):
        return False
    return True


def _index_owner_entry(raw: dict[str, Any]) -> dict[str, Any]:
    ws_id = str(raw["workspace_id"]).strip().lower()
    valid_ver_no = _strict_int(raw.get("version"))
    cur_ver = _current_version_from_doc(raw.get("content"))
    outputs: dict[str, dict[str, Any]] = {}
    if cur_ver is not None and isinstance(cur_ver.get("key_outputs"), list):
        for ko in cur_ver["key_outputs"]:
            if isinstance(ko, dict):
                sid = str(ko.get("shared_id") or "").strip()
                if sid:
                    outputs[sid] = ko
    return {
        "workspace_id": ws_id,
        "latest_valid_version_no": valid_ver_no,
        "model_version": str(cur_ver.get("id")) if cur_ver and cur_ver.get("id") else None,
        "outputs": outputs,
    }


# Mirrors ``wrap_external_untrusted_content`` in
# ``src/dalton/tools/colleague_workspace_tools.py`` and
# ``_UNTRUSTED_WRAPPER_RE`` in ``src/dalton/web_search/formatting.py``.
_UNTRUSTED_WRAPPER_RE = re.compile(
    r"^\s*<<<EXTERNAL_UNTRUSTED_CONTENT[^>]*>>>\s*(?:Source:[^\n]*\n---\n)?(.*?)\s*<<<END_EXTERNAL_UNTRUSTED_CONTENT[^>]*>>>\s*$",
    re.DOTALL,
)


def _unwrap_owner_item(item: Any) -> Any:
    if not isinstance(item, str):
        return item
    match = _UNTRUSTED_WRAPPER_RE.match(item)
    body = match.group(1) if match else item
    try:
        return json.loads(body)
    except ValueError:
        return None


def _parse_owners_snapshot(
    raw: Any, hints: list[str], owners_path: str | Path
) -> dict[str, dict[str, Any]] | None:
    """Parse a list of ``knowledge_read(doc="models")`` payloads.

    Elements may be parsed JSON objects or strings (including cross-workspace
    ``EXTERNAL_UNTRUSTED_CONTENT`` fenced outputs). Invalid items inside the
    list are skipped with a hint; a non-list root is rejected with a hint.
    """
    if not isinstance(raw, list):
        hints.append(
            f"拥有方快照文件 {owners_path} 格式无效（应为 knowledge_read(doc='models') 返回对象组成的列表），跳过拥有方最新版本核对。"
        )
        return None
    indexed: dict[str, dict[str, Any]] = {}
    skipped = 0
    for item in raw:
        candidate = _unwrap_owner_item(item)
        if not _is_knowledge_read_models_payload(candidate):
            skipped += 1
            continue
        ws_id = str(candidate["workspace_id"]).strip().lower()
        indexed[ws_id] = _index_owner_entry(candidate)
    if skipped:
        hints.append(
            f"拥有方快照文件 {owners_path} 中有 {skipped} 项不符合 knowledge_read(doc='models') 返回格式"
            "（须 ok=true、doc='models'、version 为整数且含 content），已跳过。"
        )
    return indexed


def _build_owners_latest(
    inputs: list[dict[str, Any]], owners_index: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in inputs:
        ref = item.get("ref") if isinstance(item.get("ref"), dict) else {}
        ref_ws = str(ref.get("workspace_id") or "").strip()
        ref_ws_key = ref_ws.lower()
        ref_entry_id = str(ref.get("entry_id") or "").strip()
        ref_ver_no = _strict_int(ref.get("version_no"))

        owner = owners_index.get(ref_ws_key)
        valid_ver_no = owner["latest_valid_version_no"] if owner else None
        ko = owner["outputs"].get(ref_entry_id) if (owner and ref_entry_id) else None
        version_matches: bool | None = None
        if ref_ver_no is not None and valid_ver_no is not None:
            version_matches = ref_ver_no == valid_ver_no

        rows.append(
            {
                "name": item.get("name"),
                "pair_id": item.get("pair_id"),
                "workspace_id": ref_ws or None,
                "entry_id": ref_entry_id or None,
                "ref_version_no": ref_ver_no,
                "owner_latest_valid_version_no": valid_ver_no,
                "owner_model_version": owner["model_version"] if owner else None,
                "owner_latest_valid_value": ko.get("value") if ko else None,
                "owner_latest_valid_unit": ko.get("unit") if ko else None,
                "owner_latest_valid_period": ko.get("period") if ko else None,
                "version_matches": version_matches,
                "owner_found": owner is not None,
                "entry_found": ko is not None,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Report builder
# ---------------------------------------------------------------------------


def build_shared_report(
    workspace_dir: str | Path,
    *,
    owners_path: str | Path | None = None,
) -> dict[str, Any]:
    ws = Path(workspace_dir).expanduser().resolve()
    hints: list[str] = []
    result: dict[str, Any] = {
        "workspace_dir": str(ws),
        "has_model": False,
        "version": None,
        "path": None,
        "owned": [],
        "inputs": [],
        "pairs": [],
        "hints": hints,
    }
    if owners_path is not None:
        result["owners_latest"] = []

    agenda, _ = _read_json(ws / "data" / "agenda.json")
    questions = agenda.get("open_questions") if isinstance(agenda, dict) else None
    p_keys = pending_review_keys(questions)

    models_path = ws / "data" / "models.json"
    if not models_path.is_file():
        hints.append("工作区尚未登记本方模型，暂无共用假设可核对。")
        return result

    registry, err = _read_json(models_path)
    versions = registry.get("versions") if isinstance(registry, dict) else None
    if err or not isinstance(versions, list):
        hints.append(
            f"模型登记 data/models.json 无法解析（{err or '缺少 versions 列表'}），本次跳过共用假设核对。"
        )
        return result

    version = _current_version_from_doc(registry)
    if version is None:
        cur_id = registry.get("current")
        hints.append(
            f"模型登记里找不到当前版本 {cur_id or '（未设置 current）'}，本次跳过共用假设核对。"
        )
        return result

    result["version"] = version.get("id")
    result["path"] = version.get("path")

    key_outputs = _list_field(version, "key_outputs", hints)
    raw_inputs = _list_field(version, "shared_inputs", hints)

    for ko in key_outputs:
        sid = str(ko.get("shared_id") or "").strip()
        if sid:
            entry = {k: ko.get(k) for k in _OWNED_FIELDS}
            entry["shared_id"] = sid
            result["owned"].append(entry)

    import model_readable  # lazy: openpyxl is only needed once a model is registered

    model_rel = str(version.get("path") or "").strip()
    model_file = _resolve_within_workspace(ws, model_rel) if model_rel else None
    wb_ok = False
    if not model_rel:
        hints.append(
            f"当前版本 {version.get('id')} 未登记模型文件路径，工作簿单元格核对已跳过。"
        )
    elif model_file is None:
        hints.append(
            f"当前版本 {version.get('id')} 的模型路径 {model_rel} 超出工作区目录，已跳过工作簿读取与单元格核对。"
        )
    else:
        wb_ok, wb_msg = model_readable.check_workbook_readable(model_file)
        if not wb_ok:
            hints.append(
                f"当前版本 {version.get('id')} 的模型文件 {model_rel} 无法读取"
                f"（{wb_msg}），工作簿单元格核对已跳过。"
            )
    result["has_model"] = wb_ok

    cell_values: dict[tuple[str, str], tuple[float | None, bool]] = {}
    if wb_ok and model_file is not None and raw_inputs:
        wanted: list[tuple[str, str]] = []
        seen_keys: set[tuple[str, str]] = set()
        for item in raw_inputs:
            key = _cell_key(item.get("cell"))
            if key is not None and key not in seen_keys:
                seen_keys.add(key)
                wanted.append(key)
        if wanted:
            try:
                cell_values = _read_cells(model_file, wanted)
            except Exception as exc:  # noqa: BLE001 - unreadable workbook degrades to hints
                hints.append(
                    f"读取工作簿缓存值失败（{type(exc).__name__}），工作簿单元格核对已跳过。"
                )

    enriched_inputs: list[dict[str, Any]] = []
    for item in raw_inputs:
        enriched = dict(item)
        pending = is_input_pending_review(item, p_keys)
        enriched["pending_review"] = pending

        cell_ref = item.get("cell")
        cell_val: float | None = None
        cell_matches: bool | None = None
        if isinstance(cell_ref, str) and cell_ref.strip():
            if wb_ok:
                key = _cell_key(cell_ref)
                cell_val = cell_values.get(key, (None, False))[0] if key is not None else None
                if cell_val is None:
                    hints.append(
                        f"共用假设「{item.get('name') or '未命名'}」的单元格 {cell_ref.strip()} "
                        "未读到缓存数值（单元格为空、坐标无效或公式未重算）。"
                    )
                else:
                    own_num = _finite_number(item.get("own_value"))
                    if own_num is not None:
                        cell_matches = math.isclose(
                            cell_val, own_num, rel_tol=1e-6, abs_tol=1e-9
                        )
                        if not cell_matches:
                            hints.append(
                                f"共用假设「{item.get('name') or '未命名'}」登记值（{_fmt_num(own_num)}）"
                                f"与工作簿单元格 {cell_ref.strip()} 缓存值（{_fmt_num(cell_val)}）不一致。"
                            )
        enriched["cell_value"] = cell_val
        enriched["cell_matches"] = cell_matches
        enriched_inputs.append(enriched)

    result["inputs"] = enriched_inputs
    pairs = evaluate_pairs(enriched_inputs)
    result["pairs"] = pairs

    if owners_path is not None:
        opath = _resolve_within_workspace(ws, owners_path)
        if opath is None:
            hints.append(
                f"拥有方快照路径 {owners_path} 超出工作区目录，已跳过拥有方最新版本核对。"
            )
        else:
            owners_raw, owners_err = _read_json(opath)
            if owners_err is not None:
                hints.append(
                    f"拥有方快照文件 {owners_path} 无法读取（{owners_err}），跳过拥有方最新版本核对。"
                )
            else:
                owners_index = _parse_owners_snapshot(owners_raw, hints, owners_path)
                if owners_index is not None:
                    owners_latest = _build_owners_latest(enriched_inputs, owners_index)
                    result["owners_latest"] = owners_latest
                    outdated = [
                        row for row in owners_latest if row.get("version_matches") is False
                    ]
                    if outdated:
                        hints.append(f"{len(outdated)} 条引用的拥有方已出新版本。")

    if not result["owned"] and not enriched_inputs:
        hints.append(
            f"当前版本 {version.get('id')} 尚未登记共用输出或共用假设输入。"
        )
        return result

    pending_count = sum(1 for item in enriched_inputs if item["pending_review"])
    if pending_count:
        hints.append(f"有 {pending_count} 条共用假设引用在议程中有待复核项。")

    if pairs:
        off_pairs = [p for p in pairs if p["status"] == "off"]
        stale_pairs = [p for p in pairs if p["status"] == "stale"]
        basis_mismatch_pairs = [
            p for p in pairs if p.get("unit_mismatch") or p.get("period_mismatch")
        ]
        missing_incomplete_pairs = [
            p
            for p in pairs
            if p["status"] == "incomplete"
            and not (p.get("unit_mismatch") or p.get("period_mismatch"))
        ]
        if off_pairs:
            details = "；".join(
                f"{p['pair_id']}，差额 {_fmt_num(p['abs_diff'])}，容许 {_fmt_num(p['tolerance'])}"
                for p in off_pairs
            )
            hints.append(
                f"{len(pairs)} 个对账对里 {len(off_pairs)} 个对不上：{details}。"
            )
        if stale_pairs:
            ids = "、".join(p["pair_id"] for p in stale_pairs)
            hints.append(
                f"{len(pairs)} 个对账对里 {len(stale_pairs)} 个有待复核项（stale）：{ids}。"
            )
        if basis_mismatch_pairs:
            ids = "、".join(p["pair_id"] for p in basis_mismatch_pairs)
            hints.append(
                f"对账对 {ids} 口径不一致，请按换算后的单位和期间登记。"
            )
        if missing_incomplete_pairs:
            ids = "、".join(p["pair_id"] for p in missing_incomplete_pairs)
            hints.append(
                f"{len(pairs)} 个对账对里 {len(missing_incomplete_pairs)} 个缺一侧或数值（incomplete）：{ids}。"
            )

    if not hints:
        if pairs:
            hints.append(f"共 {len(pairs)} 个对账对全部对上（tied）。")
        else:
            hints.append(
                f"当前版本 {version.get('id')} 登记了 {len(result['owned'])} 项共用输出、"
                f"{len(enriched_inputs)} 项共用假设输入，各项均正常。"
            )

    return result


_OWNER_VER_RE = re.compile(r"^(.+?)\s+(v\d+)$", re.IGNORECASE)


def _format_owner_ref(item: dict[str, Any]) -> str:
    label = str(item.get("owner_label") or "").strip()
    if label:
        if "模型" in label:
            return label
        match = _OWNER_VER_RE.match(label)
        if match:
            return f"{match.group(1)} 模型 {match.group(2)}"
        return f"{label} 模型"
    name = str(item.get("name") or "").strip()
    return name or "未命名"


def _format_side_label(items: list[dict[str, Any]], fallback: str) -> str:
    if not items:
        return fallback
    if len(items) == 1:
        return _format_owner_ref(items[0])
    refs: list[str] = []
    for item in items:
        ref = _format_owner_ref(item)
        if ref not in refs:
            refs.append(ref)
    if len(refs) == 1:
        return f"{refs[0]}（{len(items)} 项合计）"
    return f"{'、'.join(refs)} 合计"


def _format_val(val: Any, unit: str | None) -> str:
    text = _fmt_num(val)
    if text == "（无）":
        return text
    return f"{text} {unit}" if unit else text


def _clean_note(raw: Any) -> str:
    return re.sub(r"\s*[\r\n]+\s*", " ", str(raw or "")).strip()


def _collect_notes(items: list[dict[str, Any]]) -> str:
    notes: list[str] = []
    for item in items:
        note = _clean_note(item.get("note"))
        if note and note not in notes:
            notes.append(note)
    return "；".join(notes)


def _join_cn(left: str, right: str) -> str:
    return f"{left}{right}" if left.endswith("）") else f"{left} {right}"


def _render_pair_line(pair: dict[str, Any]) -> str:
    pair_id = str(pair.get("pair_id") or "未命名").strip()
    period = str(pair.get("period") or "").strip()
    title = f"{pair_id}（{period}）" if period else pair_id
    unit = str(pair.get("unit") or "").strip() or None
    side_a = pair.get("side_a") if isinstance(pair.get("side_a"), list) else []
    side_b = pair.get("side_b") if isinstance(pair.get("side_b"), list) else []
    label_a = _format_side_label(side_a, "a 侧")
    label_b = _format_side_label(side_b, "b 侧")
    val_a = _format_val(pair.get("sum_a"), unit)
    val_b = _format_val(pair.get("sum_b"), unit)
    diff_str = _format_val(pair.get("abs_diff"), unit)
    notes = _collect_notes(side_a + side_b)
    status = pair.get("status")
    seg_a = _join_cn(label_a, f"记 {val_a}")
    seg_b = _join_cn(label_b, f"记 {val_b}")

    if status == "off":
        note_part = f"；说明：{notes}" if notes else ""
        return f"- [对不上] {title}：{seg_a}，{seg_b}，差 {diff_str}{note_part}；原因：待核查"
    if status == "tied":
        suffix = f"；说明：{notes}" if notes else ""
        return f"- [对上] {title}：{seg_a}，{seg_b}，差 {diff_str}（容许内）{suffix}"
    if status == "stale":
        note_part = f"；说明：{notes}" if notes else ""
        return (
            f"- [待复核] {title}：{seg_a}，{seg_b}，差 {diff_str}{note_part}；"
            "原因：拥有方已出新版本待复核"
        )

    if pair.get("unit_mismatch") or pair.get("period_mismatch"):
        return (
            f"- [信息不全] {title}：{seg_a}，"
            f"{seg_b}；原因：两侧单位或期间口径不一致，需换算后再比"
        )
    if pair.get("unassigned"):
        return f"- [信息不全] {title}；原因：存在未标明 side（a/b）的项"
    part_a = seg_a if side_a and pair.get("sum_a") is not None else "a 侧缺失"
    part_b = seg_b if side_b and pair.get("sum_b") is not None else "b 侧缺失"
    return f"- [信息不全] {title}：{part_a}，{part_b}；原因：缺一侧或数值"


def _render_standalone_input_line(item: dict[str, Any]) -> str:
    name = str(item.get("name") or "未命名").strip()
    period = str(item.get("period") or "").strip()
    title = f"{name}（{period}）" if period else name
    owner_ref = _format_owner_ref(item)
    unit = str(item.get("unit") or "").strip() or None
    own_val = _format_val(item.get("own_value"), unit)
    owner_val = _format_val(item.get("owner_value"), unit)
    note = _clean_note(item.get("note"))
    ref = item.get("ref") if isinstance(item.get("ref"), dict) else {}
    relation = str(ref.get("relation") or "").strip()

    if item.get("pending_review"):
        val_part = f"（{own_val}）" if own_val != "（无）" else ""
        return f"- [待复核] {title}：本模型仍沿用 {owner_ref}{val_part}，拥有方已更新（待复核）"
    if item.get("adopted") is False:
        owner_part = f"{owner_ref} 为 {owner_val}" if owner_val != "（无）" else owner_ref
        reason = note or "待补充"
        return f"- [独立取值] {title}：本模型取 {own_val}（{owner_part}，理由：{reason}）"
    if relation == "derived_from":
        src = f"{owner_ref}（{owner_val}）" if owner_val != "（无）" else owner_ref
        tail = f"按「{note}」换算为 {own_val}" if note else f"换算为 {own_val}"
        return f"- [换算采用] {title}：由 {_join_cn(src, tail)}"
    val_part = f"（{own_val}）" if own_val != "（无）" else ""
    return f"- [沿用] {title}：沿用 {owner_ref}{val_part}"


def render_md(report: dict[str, Any]) -> str:
    """Render a paste-ready Markdown summary with one line per reconciliation pair."""
    lines: list[str] = []
    version = report.get("version")
    if version:
        lines.append(f"共用假设与对账（当前版本 {version}）")
    else:
        lines.append("共用假设与对账：工作区尚未登记本方模型")

    for pair in report.get("pairs") or []:
        if isinstance(pair, dict):
            lines.append(_render_pair_line(pair))

    for item in report.get("inputs") or []:
        if not isinstance(item, dict):
            continue
        pid = item.get("pair_id")
        if isinstance(pid, str) and pid.strip():
            continue
        lines.append(_render_standalone_input_line(item))

    lines.extend(f"> {h}" for h in (report.get("hints") or []))
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="model_shared.py",
        description="Read-only shared-assumption and reconciliation-pair check for one workspace.",
    )
    parser.add_argument(
        "--workspace",
        default=".",
        help="Workspace root (default: current directory)",
    )
    parser.add_argument(
        "--owners",
        default=None,
        help="Optional JSON file inside the workspace with knowledge_read(doc='models') snapshots",
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="JSON output (default)")
    fmt.add_argument(
        "--md",
        action="store_true",
        help="Markdown summary ready to paste into a report",
    )
    args = parser.parse_args(argv)

    try:
        report = build_shared_report(
            args.workspace,
            owners_path=args.owners,
        )
    except Exception as exc:  # noqa: BLE001 - read-only script always exits 0 with hints
        report = {
            "workspace_dir": args.workspace,
            "has_model": False,
            "version": None,
            "path": None,
            "owned": [],
            "inputs": [],
            "pairs": [],
            "hints": [
                f"读取共用假设时出错（{type(exc).__name__}: {exc}），本次跳过核对。"
            ],
        }
    if args.md:
        sys.stdout.write(render_md(report))
    else:
        sys.stdout.write(
            json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
