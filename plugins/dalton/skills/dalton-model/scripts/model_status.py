#!/usr/bin/env python3
"""Read-only model status for one workspace (`model_status.py`).

The single entry point skills use to read the house model's numbers: whether a
model is registered and readable, its current version and freshness
(``actuals_through`` against the latest disclosed quarter), the registered
``key_outputs``, the house vs. consensus differences from the
``model_consensus.py diff`` report bound to this model version, shared inputs,
model to-dos on the agenda, and plain-language hints.

The consensus comparison itself (basis alignment, segments, bp thresholds) stays
in ``model_consensus.py``; this script only carries its report through when the
report matches the current model file. Every state (no model, malformed fields,
unreadable files) is a normal result with hints, so a caller always continues.
The script only reads workspace files.

Usage:
    python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir . \
        [--consensus data/consensus/<YYYY-MM-DD_HHMM>_items.json] \
        [--latest-disclosed 3Q26] [--json | --md]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Read-only: the sibling scripts imported below leave no __pycache__ in the workspace.
sys.dont_write_bytecode = True

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from model_shared import (  # noqa: E402
    _OPEN_STATUSES,
    _current_version_from_doc,
    _list_field,
    _read_json,
    summarize_shared_inputs,
)

_MODEL_TODO_PREFIX = "【模型】"
_KEY_OUTPUT_FIELDS = ("name", "period", "value", "unit", "basis", "shared_id", "cell")
_DIFF_HINT_CMD = (
    "python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model <当前模型路径> "
    "--ticker <TICKER> --research-dir <R> --consensus <比对文件>"
)
_SHARED_HINT_CMD = (
    "python3 .agents/skills/dalton-model/scripts/model_shared.py --workspace ."
)


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------

_Q_PATTERNS = (
    re.compile(r"^([1-4])Q(\d{2}|\d{4})$"),  # 3Q26
    re.compile(r"^FY(\d{2}|\d{4})Q([1-4])$"),  # FY2026Q3
    re.compile(r"^([1-4])QFY(\d{2}|\d{4})$"),  # 3QFY26
    re.compile(r"^(\d{4})Q([1-4])$"),  # 2026Q3
    re.compile(r"^Q([1-4])FY(\d{2}|\d{4})$"),  # Q3 FY2026
    re.compile(r"^F?Q([1-4])(\d{4})$"),  # Q3 2026 / FQ3 2026 (earnings calendar)
)
_FY_PATTERN = re.compile(r"^(?:FY)?(\d{4}|(?<=FY)\d{2})$")


def _year(text: str) -> int:
    y = int(text)
    return y + 2000 if y < 100 else y


def parse_period(raw: Any) -> tuple[int, int, bool] | None:
    """Return ``(fiscal_year, quarter, is_annual)``; an annual period ends in quarter 4."""
    s = re.sub(r"\s+", "", str(raw or "")).upper()
    s = re.sub(r"(?<=\d)[EA]$", "", s)
    if not s:
        return None
    for idx, pat in enumerate(_Q_PATTERNS):
        m = pat.match(s)
        if not m:
            continue
        a, b = m.group(1), m.group(2)
        if idx in (0, 2, 4, 5):
            return _year(b), int(a), False
        return _year(a), int(b), False
    m = _FY_PATTERN.match(s)
    if m:
        return _year(m.group(1)), 4, True
    return None


def period_label(key: tuple[int, int, bool] | None) -> str | None:
    if key is None:
        return None
    fy, q, annual = key
    return f"FY{fy}" if annual else f"{q}Q{fy % 100:02d}"


# ---------------------------------------------------------------------------
# Small readers
# ---------------------------------------------------------------------------


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _age_days(created_at: Any) -> int | None:
    try:
        dt = datetime.fromisoformat(str(created_at))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (datetime.now(UTC).date() - dt.astimezone(UTC).date()).days


def _short_date(created_at: Any) -> str:
    text = str(created_at or "")
    return text[5:10] if re.match(r"^\d{4}-\d{2}-\d{2}", text) else text


def _report_consensus_path(doc: dict[str, Any], model_rel: str, ws: Path) -> Path | None:
    """The report's comparison file as a path in this workspace.

    The report records absolute paths from the workspace it was made in; its
    ``model_path`` minus the registered model path gives that workspace's root.
    """
    text = str(doc.get("consensus_source") or "")
    if not text:
        return None
    source = Path(text)
    if source.is_absolute():
        model_path = Path(str(doc.get("model_path") or ""))
        rel = Path(model_rel)
        if model_path.parts[-len(rel.parts) :] == rel.parts:
            root = Path(*model_path.parts[: -len(rel.parts)])
            try:
                source = source.relative_to(root)
            except ValueError:
                pass
    return (ws / source).resolve()


def _diff_report(
    ws: Path, model_sha: str, model_rel: str, consensus: Path | None
) -> tuple[Path, dict[str, Any]] | None:
    """Newest ``consensus-diff.json`` bound to this model file (and to *consensus* when given).

    A ``not_run`` report (comparison file was missing) counts as no report.
    """
    best: tuple[Path, dict[str, Any]] | None = None
    for p in (ws / "research").glob("*/model_dump/consensus-diff.json"):
        doc, err = _read_json(p)
        if (
            err
            or not isinstance(doc, dict)
            or doc.get("model_sha256") != model_sha
            or doc.get("empty_reason") == "not_run"
        ):
            continue
        if consensus is not None and _report_consensus_path(doc, model_rel, ws) != consensus:
            continue
        if best is None or str(doc.get("generated_at") or "") > str(
            best[1].get("generated_at") or ""
        ):
            best = (p, doc)
    return best


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def build_status(
    workspace_dir: str | Path,
    *,
    consensus_path: str | Path | None = None,
    latest_disclosed: str | None = None,
) -> dict[str, Any]:
    ws = Path(workspace_dir).expanduser().resolve()
    hints: list[str] = []
    latest_key = parse_period(latest_disclosed) if latest_disclosed else None
    result: dict[str, Any] = {
        "workspace_dir": str(ws),
        "has_model": False,
        "version": None,
        "path": None,
        "created_at": None,
        "age_days": None,
        "actuals_through": None,
        "latest_disclosed": {"period": period_label(latest_key), "source": "argument"}
        if latest_key
        else None,
        "lagging": "unknown",
        "house": [],
        "drivers": [],
        "vs_consensus": "unknown",
        "shared_inputs": [],
        "todos": [],
        "hints": hints,
    }

    # Model to-dos on the agenda are reported whatever the model's state.
    agenda, _ = _read_json(ws / "data" / "agenda.json")
    questions = agenda.get("open_questions") if isinstance(agenda, dict) else None
    for q in questions if isinstance(questions, list) else []:
        if not isinstance(q, dict) or q.get("status") not in _OPEN_STATUSES:
            continue
        if (
            str(q.get("question") or "").startswith(_MODEL_TODO_PREFIX)
            or q.get("origin") == "model"
        ):
            result["todos"].append(
                {k: q.get(k) for k in ("id", "question", "status", "urgency")}
            )

    models_path = ws / "data" / "models.json"
    if not models_path.is_file():
        hints.append(
            "工作区尚未登记本方模型：本方数字一节写「本方模型：尚未建立，本节数字来自一致预期」。"
        )
        return _finish(result)
    registry, err = _read_json(models_path)
    versions = registry.get("versions") if isinstance(registry, dict) else None
    if err or not isinstance(versions, list):
        hints.append(
            f"模型登记 data/models.json 无法解析（{err or '缺少 versions 列表'}）：本次按没有模型处理，数字来源写一致预期。"
        )
        return _finish(result)
    version = _current_version_from_doc(registry)
    if version is None:
        cur_id = registry.get("current")
        hints.append(
            f"模型登记里找不到当前版本 {cur_id or '（未设置 current）'}：本次按没有模型处理，数字来源写一致预期。"
        )
        return _finish(result)

    at = version.get("actuals_through")
    result.update(
        version=version.get("id"),
        path=version.get("path"),
        created_at=version.get("created_at"),
        age_days=_age_days(version.get("created_at")),
        actuals_through=at if isinstance(at, dict) else None,
        shared_inputs=_list_field(version, "shared_inputs", hints),
    )
    key_outputs = _list_field(version, "key_outputs", hints)

    import model_readable  # lazy: openpyxl is only needed once a model is registered

    model_file = ws / str(version.get("path") or "")
    ok, message = model_readable.check_workbook_readable(model_file)
    if not ok:
        hints.append(
            f"当前版本 {version.get('id')} 的模型文件 {version.get('path')} 无法读取（{message}）："
            "本次按没有模型处理，数字来源写一致预期，并留一条模型待办。"
        )
        return _finish(result, agenda_questions=questions)
    result["has_model"] = True

    for ko in key_outputs:
        entry = {k: ko.get(k) for k in _KEY_OUTPUT_FIELDS}
        result["drivers" if ko.get("kind") == "driver" else "house"].append(entry)
    if not key_outputs:
        hints.append(
            f"当前版本 {version.get('id')} 没有登记关键输出（key_outputs）：需要的本方数字请打开模型取单元格，并在引用里写明单元格。"
        )

    consensus = None
    if consensus_path:
        consensus = Path(consensus_path).expanduser()
        consensus = (consensus if consensus.is_absolute() else ws / consensus).resolve()
    found = _diff_report(
        ws, _file_sha256(model_file), str(version.get("path") or ""), consensus
    )
    if found is not None:
        # Carried as written, diagnostics (empty_reason, basis_warnings, ...) included.
        result["vs_consensus"] = {
            "report": found[0].relative_to(ws).as_posix(),
            **found[1],
        }
    else:
        which = f"且使用比对文件 {consensus_path} " if consensus_path else ""
        hints.append(
            f"没有找到针对当前模型文件{which}的一致预期差异报告；需要本方与一致预期对照时，先运行 `{_DIFF_HINT_CMD}`。"
        )
    return _finish(result, agenda_questions=questions)


def _shared_hint(result: dict[str, Any], agenda_questions: Any) -> str | None:
    shared_inputs = result.get("shared_inputs") or []
    if shared_inputs:
        summary = summarize_shared_inputs(shared_inputs, agenda_questions)
        parts = [
            f"本模型引用 {summary['inputs']} 个共用假设，其中 {summary['pending_review']} 条待复核"
        ]
        if summary["pairs"]:
            parts.append(f"{summary['pairs']} 个对账对里 {summary['off']} 个对不上")
        return f"{'；'.join(parts)}；详情可运行 `{_SHARED_HINT_CMD}`。"
    owned_count = sum(
        1
        for ko in (result.get("house") or []) + (result.get("drivers") or [])
        if isinstance(ko, dict) and str(ko.get("shared_id") or "").strip()
    )
    if owned_count:
        return f"本模型登记了 {owned_count} 项共用输出（shared_id）；详情可运行 `{_SHARED_HINT_CMD}`。"
    return None


def _finish(
    result: dict[str, Any], *, agenda_questions: Any = None
) -> dict[str, Any]:
    hints: list[str] = result["hints"]
    at_key = parse_period((result.get("actuals_through") or {}).get("period"))
    latest_key = parse_period((result.get("latest_disclosed") or {}).get("period"))
    if result["has_model"]:
        age = result.get("age_days")
        age_text = f"登记距今 {age} 天" if age is not None else "登记时间未知"
        if at_key is None:
            hints.append(
                f"模型登记没有记录实际值期间（actuals_through），无法判断是否落后；{age_text}。"
            )
        elif latest_key is None:
            hints.append(
                f"模型实际值到 {period_label(at_key)}；没有给出最新已披露季度（--latest-disclosed），落后与否待定；{age_text}。"
            )
        else:
            result["lagging"] = (at_key[0], at_key[1]) < (latest_key[0], latest_key[1])
            if result["lagging"]:
                hints.append(
                    f"模型实际值到 {period_label(at_key)}，落后于最新已披露季度 {period_label(latest_key)}："
                    f"{period_label(latest_key)} 实际值待更新。"
                )
        report = result["vs_consensus"]
        items = report.get("items") if isinstance(report, dict) else None
        for row in items if isinstance(items, list) else []:
            if isinstance(row, dict) and row.get("exceeds_threshold"):
                source = row.get("source_type") or "外部预期"
                why = (
                    f"已登记理由：{row['rationale']}"
                    if row.get("rationale")
                    else "尚未登记理由，报告里写一句理由"
                )
                hints.append(
                    f"{row.get('period')} {row.get('metric')} 本方与{source}的差异超过 {row.get('threshold')} 阈值；{why}。"
                )
    shared_hint = _shared_hint(result, agenda_questions)
    if shared_hint:
        hints.append(shared_hint)
    if result["todos"]:
        hints.append(
            f"议程里有 {len(result['todos'])} 条模型待办：时间够就先处理并关闭，时间紧就保留。"
        )
    if not hints:
        hints.append(
            f"本方模型 {result['version']} 可用，实际值到 {period_label(at_key)}，与最新已披露季度一致。"
        )
    return result


def render_md(status: dict[str, Any]) -> str:
    lines: list[str] = []
    if status["has_model"]:
        at = period_label(
            parse_period((status.get("actuals_through") or {}).get("period"))
        )
        parts = [f"实际值到 {at}" if at else "实际值期间未登记"]
        if status["lagging"] is True:
            parts.append(f"{status['latest_disclosed']['period']} 实际值待更新")
        parts.append(f"{_short_date(status['created_at'])} 登记")
        lines.append(f"本方模型 {status['version']}（{'，'.join(parts)}）")
        for ko in status["house"] + status["drivers"]:
            label = " ".join(str(x) for x in (ko.get("period"), ko.get("name")) if x)
            unit = f" {ko['unit']}" if ko.get("unit") else ""
            lines.append(f"- {label}：{ko.get('value')}{unit}")
    else:
        lines.append("本方模型：尚未建立，本节数字来自一致预期")
    lines.extend(f"> {h}" for h in status["hints"])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="model_status.py",
        description="Read-only status of the workspace's house model.",
    )
    parser.add_argument(
        "--workspace-dir",
        default=".",
        help="Workspace root (default: current directory)",
    )
    parser.add_argument(
        "--consensus",
        default=None,
        help="Use only a diff report generated from this consensus comparison file",
    )
    parser.add_argument(
        "--latest-disclosed", default=None, help="Latest disclosed quarter, e.g. 3Q26"
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="JSON output (default)")
    fmt.add_argument(
        "--md", action="store_true", help="A few lines ready to paste into a data pack"
    )
    args = parser.parse_args(argv)

    try:
        status = build_status(
            args.workspace_dir,
            consensus_path=args.consensus,
            latest_disclosed=args.latest_disclosed,
        )
    except Exception as exc:  # noqa: BLE001 - a status read never stops the caller's run
        status = {
            "workspace_dir": args.workspace_dir,
            "has_model": False,
            "lagging": "unknown",
            "vs_consensus": "unknown",
            "house": [],
            "drivers": [],
            "hints": [
                f"读取模型状态时出错（{type(exc).__name__}: {exc}）：本次按没有模型处理，数字来源写一致预期。"
            ],
        }
    if args.md:
        sys.stdout.write(render_md(status))
    else:
        sys.stdout.write(
            json.dumps(status, ensure_ascii=False, indent=2, default=str) + "\n"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
