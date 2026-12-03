#!/usr/bin/env python3
"""Run ``run_check_draft`` against an exported local directory and optionally score blind injected errors.

Uses ``LocalDirBackend`` so all workspace file reads and sidecar writes
(``.audit.md``, ``.annotated.md``, ``.audit.cache.json``) stay inside ``--dir``
without modifying production workspace files or knowledge documents.

Example:
    .venv/bin/python scripts/dalton/evals/check_draft_blind/run_blind.py \\
        --workspace-id <WORKSPACE_UUID> \\
        --user-id <USER_ID> \\
        --dir /tmp/blind_sample_hk \\
        --draft-path drafts/2026-10-01-memo.md \\
        --answer-key /tmp/blind_sample_hk_answers.json
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import hashlib
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any
import uuid

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.dalton.evals.check_draft_blind.local_backend import (  # noqa: E402
    LocalDirBackend,
)
from src.dalton.publish.service import run_check_draft  # noqa: E402
from src.server.database.pool import get_or_create_pool  # noqa: E402

STATUS_VERIFIED = "已核实"
STATUS_CONTRADICTED = "冲突"
STATUS_UNVERIFIED = "来源里没有"
STATUS_UNCERTAIN = "无法判断"
STATUS_NOT_REQUIRED = "不需核实"
STATUS_MISSING = "未匹配"

CANONICAL_ERROR_CATEGORIES: tuple[str, ...] = (
    "期间错误",
    "方向错误",
    "数量级错误",
    "公式错误",
    "跨主体/跨口径错误",
)

_CATEGORY_ALIASES: dict[str, str] = {
    # 1. 期间错误
    "期间错误": "期间错误",
    "期间": "期间错误",
    "期间错": "期间错误",
    "跨期": "期间错误",
    "跨期错误": "期间错误",
    "period": "期间错误",
    "period_error": "期间错误",
    "wrong_period": "期间错误",
    # 2. 方向错误
    "方向错误": "方向错误",
    "方向": "方向错误",
    "方向错": "方向错误",
    "符号错误": "方向错误",
    "正负错误": "方向错误",
    "direction": "方向错误",
    "direction_error": "方向错误",
    "sign": "方向错误",
    "sign_error": "方向错误",
    # 3. 数量级错误
    "数量级错误": "数量级错误",
    "数量级": "数量级错误",
    "量级错误": "数量级错误",
    "量级": "数量级错误",
    "单位数量级错误": "数量级错误",
    "十倍错误": "数量级错误",
    "magnitude": "数量级错误",
    "magnitude_error": "数量级错误",
    "scale": "数量级错误",
    "scale_error": "数量级错误",
    "order_of_magnitude": "数量级错误",
    "unit_scale": "数量级错误",
    # 4. 公式错误
    "公式错误": "公式错误",
    "公式": "公式错误",
    "计算错误": "公式错误",
    "推算错误": "公式错误",
    "算术错误": "公式错误",
    "formula": "公式错误",
    "formula_error": "公式错误",
    "math": "公式错误",
    "math_error": "公式错误",
    "arithmetic": "公式错误",
    "derived": "公式错误",
    "derived_error": "公式错误",
    # 5. 跨主体/跨口径错误
    "跨主体/跨口径错误": "跨主体/跨口径错误",
    "跨主体/跨口径": "跨主体/跨口径错误",
    "跨主体错误": "跨主体/跨口径错误",
    "跨口径错误": "跨主体/跨口径错误",
    "跨主体": "跨主体/跨口径错误",
    "跨口径": "跨主体/跨口径错误",
    "主体/口径错误": "跨主体/跨口径错误",
    "主体口径错误": "跨主体/跨口径错误",
    "entity_caliber": "跨主体/跨口径错误",
    "entity_caliber_error": "跨主体/跨口径错误",
    "cross_entity": "跨主体/跨口径错误",
    "cross_caliber": "跨主体/跨口径错误",
    "entity": "跨主体/跨口径错误",
    "caliber": "跨主体/跨口径错误",
    "scope": "跨主体/跨口径错误",
}


def _load_dotenv_if_present() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    env_path = REPO_ROOT / ".env"
    if env_path.is_file():
        load_dotenv(env_path, override=False)


def normalize_error_category(raw_category: Any) -> str:
    """Normalize an answer-key error category into one of the 5 canonical names when recognized."""
    cleaned = " ".join(str(raw_category or "").strip().split())
    if not cleaned:
        return "未分类"
    key = cleaned.lower().replace("-", "_").replace(" ", "")
    if cleaned in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[cleaned]
    if key in _CATEGORY_ALIASES:
        return _CATEGORY_ALIASES[key]
    return cleaned


def _compact_ws(text: Any) -> str:
    return " ".join(str(text or "").split())


def _no_ws(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _contains_whole_number_token(haystack: str, needle: str) -> bool:
    """Return True if ``needle`` occurs in ``haystack`` without slicing inside a larger numeric token."""
    if not haystack or not needle:
        return False
    start = 0
    n_len = len(needle)
    h_len = len(haystack)
    needle_starts_digit = needle[0].isdigit()
    needle_ends_digit = needle[-1].isdigit()

    while True:
        pos = haystack.find(needle, start)
        if pos < 0:
            return False
        end = pos + n_len
        ok = True
        if pos > 0 and needle_starts_digit:
            prev = haystack[pos - 1]
            if prev.isdigit():
                ok = False
            elif prev in ".," and pos >= 2 and haystack[pos - 2].isdigit():
                ok = False
        if ok and end < h_len and needle_ends_digit:
            nxt = haystack[end]
            if nxt.isdigit():
                ok = False
            elif nxt in ".," and end + 1 < h_len and haystack[end + 1].isdigit():
                ok = False
        if ok:
            return True
        start = pos + 1


def _reason_for_verified(item: dict[str, Any]) -> str:
    hint = str(item.get("hint") or "").strip()
    if hint:
        return hint
    v_by = str(item.get("verified_by") or item.get("kind") or "").strip()
    ref = str(item.get("ref") or "").strip()
    quote = str(item.get("quote") or item.get("excerpt") or "").strip()
    parts: list[str] = []
    if v_by and ref:
        parts.append(f"已核实（{v_by}：{ref}）")
    elif ref:
        parts.append(f"已核实（{ref}）")
    elif v_by:
        parts.append(f"已核实（{v_by}）")
    else:
        parts.append("已核实")
    if quote and quote not in parts[0]:
        parts.append(f"引文：「{quote}」")
    return "；".join(parts)


def _reason_for_contradicted(item: dict[str, Any]) -> str:
    hint = str(item.get("hint") or "").strip()
    ref = str(item.get("ref") or "").strip()
    quote = str(item.get("quote") or item.get("excerpt") or "").strip()
    if hint:
        if ref and ref not in hint and quote:
            return f"{hint}（来源 {ref} 原文：「{quote}」）"
        return hint
    if ref and quote:
        return f"与来源 {ref} 原文「{quote}」数值冲突"
    return "与来源冲突"


def _reason_for_unverified(item: dict[str, Any]) -> str:
    hint = str(item.get("hint") or "").strip()
    cat = str(item.get("unverified_category") or "").strip()
    if hint and cat and cat not in hint:
        return f"{cat}：{hint}"
    return hint or cat or STATUS_UNVERIFIED


def _reason_for_uncertain(item: dict[str, Any]) -> str:
    hint = str(item.get("hint") or "").strip()
    inc = str(item.get("incomplete_reason") or "").strip()
    if hint:
        return f"{hint}（{inc}）" if inc and inc not in hint else hint
    return f"无法判断（{inc}）" if inc else STATUS_UNCERTAIN


def extract_figure_records(
    audit_dict: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Flatten ``AuditResult.to_dict()`` into per-figure status records.

    Returns ``(audited_figures, incidental_figures)``:
    - ``audited_figures`` covers the 4 factual statuses:
      ``已核实`` / ``冲突`` / ``来源里没有`` / ``无法判断``.
    - ``incidental_figures`` covers ``incidental_items`` (``不需核实``).
    """
    verified_raw = audit_dict.get("verified_items")
    if not isinstance(verified_raw, list):
        verified_raw = audit_dict.get("matches") or []
    contradicted_raw = audit_dict.get("contradicted_items") or []
    unverified_raw = audit_dict.get("unverified_items") or []
    uncertain_raw = audit_dict.get("uncertain_items") or []
    incidental_raw = audit_dict.get("incidental_items") or []

    audited: list[dict[str, Any]] = []

    def _base(item: dict[str, Any], *, status: str, status_code: str, reason: str) -> dict[str, Any]:
        return {
            "id": str(item.get("id") or ""),
            "status": status,
            "status_code": status_code,
            "line": int(item.get("line") or 0),
            "raw": str(item.get("raw") or ""),
            "sentence": str(item.get("sentence") or ""),
            "section": str(item.get("section") or ""),
            "metric": str(item.get("metric") or ""),
            "period": str(item.get("period") or ""),
            "reason": reason,
            "ref": str(item.get("ref") or ""),
            "quote": str(item.get("quote") or item.get("excerpt") or ""),
            "verified_by": str(item.get("verified_by") or ""),
            "unverified_category": str(item.get("unverified_category") or ""),
            "incomplete_reason": str(item.get("incomplete_reason") or ""),
        }

    for item in verified_raw:
        if isinstance(item, dict):
            audited.append(
                _base(
                    item,
                    status=STATUS_VERIFIED,
                    status_code="verified",
                    reason=_reason_for_verified(item),
                )
            )
    for item in contradicted_raw:
        if isinstance(item, dict):
            audited.append(
                _base(
                    item,
                    status=STATUS_CONTRADICTED,
                    status_code="contradicted",
                    reason=_reason_for_contradicted(item),
                )
            )
    for item in unverified_raw:
        if isinstance(item, dict):
            audited.append(
                _base(
                    item,
                    status=STATUS_UNVERIFIED,
                    status_code="unverified",
                    reason=_reason_for_unverified(item),
                )
            )
    for item in uncertain_raw:
        if isinstance(item, dict):
            audited.append(
                _base(
                    item,
                    status=STATUS_UNCERTAIN,
                    status_code="uncertain",
                    reason=_reason_for_uncertain(item),
                )
            )

    incidental: list[dict[str, Any]] = []
    for item in incidental_raw:
        if isinstance(item, dict):
            cat = str(item.get("incidental_category") or item.get("category") or "附带数字")
            incidental.append(
                _base(
                    item,
                    status=STATUS_NOT_REQUIRED,
                    status_code="incidental",
                    reason=f"附带数字（{cat}）",
                )
            )

    audited.sort(key=lambda r: (r["line"], r["id"], r["raw"]))
    incidental.sort(key=lambda r: (r["line"], r["id"], r["raw"]))
    return audited, incidental


def load_answer_key(path: str | Path) -> list[dict[str, Any]]:
    """Load an answer-key JSON file listing injected errors (line, snippet, category)."""
    raw_obj = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw_obj, list):
        items = raw_obj
    elif isinstance(raw_obj, dict):
        for key in ("errors", "injected_errors", "items"):
            val = raw_obj.get(key)
            if isinstance(val, list):
                items = val
                break
        else:
            raise ValueError(
                "Answer key JSON object must contain a list under 'errors', 'injected_errors', or 'items'."
            )
    else:
        raise ValueError("Answer key JSON must be a list or an object containing an error list.")

    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(items, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Answer key entry #{idx} must be a JSON object.")
        raw_line = entry.get("line")
        if raw_line is None:
            raw_line = entry.get("line_no")
        if raw_line is None:
            raw_line = entry.get("行号")
        if raw_line is None or isinstance(raw_line, bool):
            raise ValueError(f"Answer key entry #{idx} is missing integer 'line'.")
        line_no = int(raw_line)
        snippet = (
            entry.get("snippet")
            if entry.get("snippet") is not None
            else (
                entry.get("raw")
                if entry.get("raw") is not None
                else (
                    entry.get("text")
                    if entry.get("text") is not None
                    else (
                        entry.get("原文片段")
                        if entry.get("原文片段") is not None
                        else entry.get("原文")
                    )
                )
            )
        )
        snippet_str = str(snippet or "").strip()
        if not snippet_str:
            raise ValueError(f"Answer key entry #{idx} is missing non-empty 'snippet'.")
        raw_cat = (
            entry.get("category")
            if entry.get("category") is not None
            else (
                entry.get("type")
                if entry.get("type") is not None
                else entry.get("类别")
            )
        )
        raw_cat_str = str(raw_cat or "").strip()
        normalized.append(
            {
                "id": str(entry.get("id") or f"E-{idx:02d}"),
                "line": line_no,
                "snippet": snippet_str,
                "raw_category": raw_cat_str,
                "category": normalize_error_category(raw_cat_str),
                "truth": str(entry.get("truth") or entry.get("原值") or "").strip(),
                "note": str(entry.get("note") or entry.get("description") or "").strip(),
            }
        )
    return normalized


_NUM_CORE_RE = re.compile(r"[+\-−]?\d[\d,]*(?:\.\d+)?")


def _find_whole_token_span(haystack: str, needle: str) -> tuple[int, int] | None:
    """Return the first ``(start, end)`` span where ``needle`` matches as a whole numeric token in ``haystack``."""
    if not haystack or not needle:
        return None
    start = 0
    n_len = len(needle)
    h_len = len(haystack)
    needle_starts_digit = needle[0].isdigit()
    needle_ends_digit = needle[-1].isdigit()

    while True:
        pos = haystack.find(needle, start)
        if pos < 0:
            return None
        end = pos + n_len
        ok = True
        if pos > 0 and needle_starts_digit:
            prev = haystack[pos - 1]
            if prev.isdigit():
                ok = False
            elif prev in ".," and pos >= 2 and haystack[pos - 2].isdigit():
                ok = False
        if ok and end < h_len and needle_ends_digit:
            nxt = haystack[end]
            if nxt.isdigit():
                ok = False
            elif nxt in ".," and end + 1 < h_len and haystack[end + 1].isdigit():
                ok = False
        if ok:
            return pos, end
        start = pos + 1


def _snippet_diff_span(snip_nows: str, truth_nows: str) -> tuple[int, int] | None:
    """Return the changed ``(start, end)`` span inside ``snip_nows`` relative to ``truth_nows``."""
    if not snip_nows or not truth_nows or snip_nows == truth_nows:
        return None
    n_s, n_t = len(snip_nows), len(truth_nows)
    pre = 0
    while pre < n_s and pre < n_t and snip_nows[pre] == truth_nows[pre]:
        pre += 1
    suf = 0
    while suf < (n_s - pre) and suf < (n_t - pre) and snip_nows[n_s - 1 - suf] == truth_nows[n_t - 1 - suf]:
        suf += 1
    return pre, max(pre + 1, n_s - suf)


def _match_answer_entry(
    entry: dict[str, Any],
    same_line_figures: list[dict[str, Any]],
    used_indices: set[int],
) -> tuple[int | None, dict[str, Any] | None, int]:
    """Find the best-matching figure on the same line for an answer-key entry.

    When ``entry`` provides ``truth``, disambiguates multi-figure snippets by preferring
    the figure overlapping or closest to the mutated span between ``snippet`` and ``truth``.
    Returns ``(candidate_index, matched_figure, tied_candidate_count)``.
    """
    if not same_line_figures:
        return None, None, 0

    snip_compact = _compact_ws(entry["snippet"]).lower()
    snip_nows = _no_ws(entry["snippet"])
    truth_nows = _no_ws(entry.get("truth") or "")
    diff_span = _snippet_diff_span(snip_nows, truth_nows)

    scored: list[tuple[tuple[int, int, int, int, int, int], int, dict[str, Any]]] = []
    for idx, fig in enumerate(same_line_figures):
        raw_nows = _no_ws(fig.get("raw") or "")
        sent_compact = _compact_ws(fig.get("sentence") or "").lower()
        sent_nows = _no_ws(fig.get("sentence") or "")
        in_sentence = 1 if (snip_compact and snip_compact in sent_compact) or (snip_nows and snip_nows in sent_nows) else 0
        unused_bonus = 1 if idx not in used_indices else 0

        tier = 0
        match_len = 0
        tok_span: tuple[int, int] | None = None
        if raw_nows and raw_nows == snip_nows:
            tier = 5
            match_len = len(raw_nows)
            tok_span = (0, len(snip_nows))
        elif raw_nows and (sp := _find_whole_token_span(snip_nows, raw_nows)) is not None:
            tier = 4
            match_len = len(raw_nows)
            tok_span = sp
        elif raw_nows and (m_core := _NUM_CORE_RE.search(raw_nows)) and (sp := _find_whole_token_span(snip_nows, m_core.group(0))) is not None:
            tier = 3
            match_len = len(m_core.group(0))
            tok_span = sp
        elif raw_nows and _contains_whole_number_token(raw_nows, snip_nows):
            tier = 2
            match_len = len(snip_nows)
        elif in_sentence:
            tier = 1
            match_len = len(snip_nows)

        if tier > 0:
            diff_overlap = 0
            diff_prox = 0
            if diff_span is not None and tok_span is not None:
                ds, de = diff_span
                ts, te = tok_span
                if ts < de and ds < te:
                    diff_overlap = 2
                else:
                    dist = min(abs(ts - de), abs(ds - te))
                    diff_overlap = 1
                    diff_prox = -dist
            # When truth diff is available, prioritize figures overlapping/closest to the mutated span,
            # while still preferring actual token matches over sentence-only fallback.
            has_tok = 1 if tier >= 3 else 0
            if diff_span is not None:
                score_key = (has_tok, diff_overlap, diff_prox, tier, match_len, unused_bonus)
            else:
                score_key = (tier, match_len, in_sentence, 0, 0, unused_bonus)
            scored.append((score_key, idx, fig))

    if not scored:
        return None, None, 0

    scored.sort(key=lambda item: (item[0], -item[1]), reverse=True)
    best_semantic_key = scored[0][0][:5]
    tied = [item for item in scored if item[0][:5] == best_semantic_key]
    chosen_idx, chosen_fig = scored[0][1], scored[0][2]
    return chosen_idx, chosen_fig, len(tied)


def _empty_category_bucket() -> dict[str, Any]:
    return {
        "total": 0,
        "contradicted_count": 0,
        "recall": 0.0,
        "false_verified_count": 0,
        "unverified_count": 0,
        "uncertain_count": 0,
        "not_required_count": 0,
        "missing_count": 0,
    }


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    total = int(bucket["total"])
    bucket["recall"] = round(bucket["contradicted_count"] / total, 4) if total > 0 else 0.0
    return bucket


def score_answer_key(
    answer_entries: list[dict[str, Any]],
    audited_figures: list[dict[str, Any]],
    incidental_figures: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Score audited figures against injected-error answer key entries.

    Computes overall recall (fraction judged ``冲突``), false-verified count
    (count judged ``已核实``), and per-category breakdowns across the 5 canonical
    error classes (plus any custom category names present in ``answer_entries``).
    """
    all_figures = list(audited_figures) + list(incidental_figures or [])
    by_line: dict[int, list[dict[str, Any]]] = {}
    for fig in all_figures:
        by_line.setdefault(int(fig.get("line") or 0), []).append(fig)

    used_by_line: dict[int, set[int]] = {}
    overall = _empty_category_bucket()
    by_category: dict[str, dict[str, Any]] = {
        cat: _empty_category_bucket() for cat in CANONICAL_ERROR_CATEGORIES
    }
    details: list[dict[str, Any]] = []

    for entry in answer_entries:
        line_no = int(entry["line"])
        cat = normalize_error_category(entry.get("category") or entry.get("raw_category"))
        if cat not in by_category:
            by_category[cat] = _empty_category_bucket()

        line_figs = by_line.get(line_no, [])
        used = used_by_line.setdefault(line_no, set())
        matched_idx, matched_fig, tied_cnt = _match_answer_entry(entry, line_figs, used)
        if matched_idx is not None:
            used.add(matched_idx)

        observed_status = (
            str(matched_fig.get("status") or STATUS_MISSING)
            if matched_fig is not None
            else STATUS_MISSING
        )

        for bucket in (overall, by_category[cat]):
            bucket["total"] += 1
            if observed_status == STATUS_CONTRADICTED:
                bucket["contradicted_count"] += 1
            elif observed_status == STATUS_VERIFIED:
                bucket["false_verified_count"] += 1
            elif observed_status == STATUS_UNVERIFIED:
                bucket["unverified_count"] += 1
            elif observed_status == STATUS_UNCERTAIN:
                bucket["uncertain_count"] += 1
            elif observed_status == STATUS_NOT_REQUIRED:
                bucket["not_required_count"] += 1
            else:
                bucket["missing_count"] += 1

        details.append(
            {
                "id": entry.get("id", ""),
                "line": line_no,
                "snippet": entry["snippet"],
                "category": cat,
                "raw_category": entry.get("raw_category", cat),
                "observed_status": observed_status,
                "matched_figure_id": matched_fig.get("id", "") if matched_fig else "",
                "matched_raw": matched_fig.get("raw", "") if matched_fig else "",
                "reason": matched_fig.get("reason", "") if matched_fig else "",
                "ref": matched_fig.get("ref", "") if matched_fig else "",
                "quote": matched_fig.get("quote", "") if matched_fig else "",
                "matched_candidates_count": tied_cnt,
            }
        )

    _finalize_bucket(overall)
    for bucket in by_category.values():
        _finalize_bucket(bucket)

    return {
        **overall,
        "pass_criteria": {
            "recall_ge_0_9": overall["total"] > 0 and overall["recall"] >= 0.9,
            "zero_false_verified": overall["false_verified_count"] == 0,
        },
        "by_category": by_category,
        "details": details,
    }


def _sidecar_rel_paths(draft_path: str) -> tuple[str, str, str]:
    p = Path(draft_path)
    stem = p.stem
    parent = str(p.parent) if str(p.parent) != "." else "drafts"
    return (
        f"{parent}/{stem}.audit.md",
        f"{parent}/{stem}.annotated.md",
        f"{parent}/{stem}.audit.cache.json",
    )


def clear_local_sidecar_caches(backend: LocalDirBackend, draft_path: str) -> list[str]:
    """Delete pre-existing local audit sidecars inside ``backend.root_path`` for cold-start runs."""
    removed: list[str] = []
    for rel_path in _sidecar_rel_paths(draft_path):
        try:
            local_p = backend.local_path_for(rel_path)
        except ValueError:
            continue
        if local_p.is_file():
            local_p.unlink()
            removed.append(rel_path)
    return removed


def build_result_payload(
    *,
    workspace_id: str,
    user_id: str,
    draft_path: str,
    backend: LocalDirBackend,
    check_res: dict[str, Any],
    elapsed_s: float,
    cleared_sidecars: list[str],
    scoring: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the serializable ``result.json`` payload from ``run_check_draft`` output."""
    audit_dict = check_res.get("audit") if isinstance(check_res.get("audit"), dict) else {}
    audited_figures, incidental_figures = extract_figure_records(audit_dict)

    audit_rel_path = str(check_res.get("audit_path") or "")
    annotated_rel_path = str(check_res.get("annotated_path") or "")
    audit_abs_path = (
        str(backend.local_path_for(audit_rel_path)) if audit_rel_path else ""
    )
    annotated_abs_path = (
        str(backend.local_path_for(annotated_rel_path)) if annotated_rel_path else ""
    )

    payload: dict[str, Any] = {
        "ok": bool(check_res.get("ok")),
        "workspace_id": workspace_id,
        "user_id": user_id,
        "draft_path": draft_path,
        "audit_path": audit_abs_path,
        "audit_rel_path": audit_rel_path,
        "annotated_path": annotated_abs_path,
        "elapsed_s": round(elapsed_s, 3),
        "reused": bool(check_res.get("reused", False)),
        "cleared_local_sidecars": cleared_sidecars,
        "audit_model": str(audit_dict.get("audit_model") or ""),
        "prompt_version": str(audit_dict.get("prompt_version") or ""),
        "message": str(check_res.get("message") or ""),
        "summary": {
            "total_extracted": int(audit_dict.get("figures") or 0),
            STATUS_VERIFIED: sum(1 for f in audited_figures if f["status"] == STATUS_VERIFIED),
            STATUS_CONTRADICTED: sum(1 for f in audited_figures if f["status"] == STATUS_CONTRADICTED),
            STATUS_UNVERIFIED: sum(1 for f in audited_figures if f["status"] == STATUS_UNVERIFIED),
            STATUS_UNCERTAIN: sum(1 for f in audited_figures if f["status"] == STATUS_UNCERTAIN),
            "timed_out": int(audit_dict.get("timed_out") or 0),
            "exempt": int(audit_dict.get("exempt") or 0),
            "incidental": len(incidental_figures),
            "unverified_by_reason": dict(audit_dict.get("unverified_by_reason") or {}),
            "category_counts": dict(audit_dict.get("category_counts") or {}),
            "broken_ref_keys": list(audit_dict.get("broken_ref_keys") or []),
        },
        "figures": audited_figures,
        "incidental_figures": incidental_figures,
    }
    if scoring is not None:
        payload["scoring"] = scoring
    return payload


def _print_console_summary(payload: dict[str, Any], result_json_path: Path) -> None:
    s = payload["summary"]
    print(f"audit_md:    {payload['audit_path']}")
    print(f"result_json: {result_json_path}")
    print(
        f"elapsed_s:   {payload['elapsed_s']:.3f}s "
        f"(reused={payload['reused']}, model={payload['audit_model'] or 'default'})"
    )
    print(
        "counts:      "
        f"已核实={s[STATUS_VERIFIED]} / 冲突={s[STATUS_CONTRADICTED]} / "
        f"来源里没有={s[STATUS_UNVERIFIED]} / 无法判断={s[STATUS_UNCERTAIN]} "
        f"(超时={s['timed_out']}, 豁免={s['exempt']}, 附带={s['incidental']})"
    )
    scoring = payload.get("scoring")
    if isinstance(scoring, dict):
        print(
            "blind_score: "
            f"召回(判冲突)={scoring['contradicted_count']}/{scoring['total']} "
            f"({scoring['recall'] * 100:.1f}%), "
            f"误核实(判已核实)={scoring['false_verified_count']}"
        )
        for cat, stats in (scoring.get("by_category") or {}).items():
            print(
                f"  - {cat}: 冲突={stats['contradicted_count']}/{stats['total']} "
                f"({stats['recall'] * 100:.1f}%), 误核实={stats['false_verified_count']}, "
                f"来源里没有={stats['unverified_count']}, 无法判断={stats['uncertain_count']}, "
                f"不需核实={stats['not_required_count']}, 未匹配={stats['missing_count']}"
            )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run run_check_draft(use_llm_judge=True) against a local exported "
            "workspace directory using LocalDirBackend and emit result.json."
        )
    )
    parser.add_argument("--workspace-id", required=True, help="Workspace UUID.")
    parser.add_argument("--user-id", required=True, help="User ID for access & LLM judge.")
    parser.add_argument(
        "--dir",
        required=True,
        dest="export_dir",
        help="Local directory exported by export_workspace.py.",
    )
    parser.add_argument(
        "--draft-path",
        required=True,
        help="Workspace-relative draft markdown path inside --dir.",
    )
    parser.add_argument(
        "--facts-path",
        default=None,
        help="Optional explicit workspace-relative facts.md path.",
    )
    parser.add_argument(
        "--answer-key",
        default=None,
        help="Optional JSON answer key listing injected errors (line, snippet, category).",
    )
    parser.add_argument(
        "--result-json",
        default=None,
        help="Output path for result.json (default: <dir>/result.json).",
    )
    parser.add_argument(
        "--keep-cache",
        action="store_true",
        help="Keep existing local .audit.md / .audit.cache.json (default clears them for cold-start timing).",
    )
    return parser


@contextmanager
def _isolate_cold_start_journal() -> Any:
    """Give each cold-start blind run a unique ``scope_ref`` so Postgres ``dalton_llm_journal``
    never replays cached responses from an earlier run (e.g. orig -> injected)."""
    from src.dalton.publish import audit as audit_mod

    orig_assist = audit_mod.assist_json
    if orig_assist is None:
        yield
        return
    run_tag = uuid.uuid4().hex[:12]

    async def _scoped_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> Any:
        if not kwargs.get("scope_ref"):
            p_json = json.dumps(
                payload if isinstance(payload, dict) else {"value": payload},
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            )
            p_sha = hashlib.sha256(p_json.encode("utf-8")).hexdigest()[:24]
            kwargs["scope_ref"] = f"blind:{run_tag}:{task}:{p_sha}"
        return await orig_assist(task, instructions, payload, schema, **kwargs)

    audit_mod.assist_json = _scoped_assist
    try:
        yield
    finally:
        audit_mod.assist_json = orig_assist


async def _run_cli(args: argparse.Namespace) -> int:
    _load_dotenv_if_present()
    pub_logger = logging.getLogger("src.dalton.publish")
    pub_logger.setLevel(logging.INFO)
    if not pub_logger.handlers:
        _h = logging.StreamHandler(sys.stderr)
        _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        pub_logger.addHandler(_h)
        pub_logger.propagate = False
    backend = LocalDirBackend(args.export_dir)
    result_json_path = (
        Path(args.result_json).expanduser().resolve()
        if args.result_json
        else (backend.root_path / "result.json")
    )

    answer_entries = load_answer_key(args.answer_key) if args.answer_key else None
    cleared_sidecars = (
        [] if args.keep_cache else clear_local_sidecar_caches(backend, args.draft_path)
    )

    pool = get_or_create_pool()
    await pool.open()
    try:
        t0 = time.perf_counter()
        if args.keep_cache:
            check_res = await run_check_draft(
                workspace_id=args.workspace_id,
                draft_path=args.draft_path,
                facts_path=args.facts_path,
                backend=backend,
                use_llm_judge=True,
                user_id=args.user_id,
            )
        else:
            with _isolate_cold_start_journal():
                check_res = await run_check_draft(
                    workspace_id=args.workspace_id,
                    draft_path=args.draft_path,
                    facts_path=args.facts_path,
                    backend=backend,
                    use_llm_judge=True,
                    user_id=args.user_id,
                )
        elapsed_s = time.perf_counter() - t0
    finally:
        await pool.close()

    if not check_res.get("ok"):
        print(
            f"ERROR: run_check_draft failed ({elapsed_s:.3f}s): {check_res.get('message')}",
            file=sys.stderr,
        )
        return 1

    audit_dict = check_res.get("audit") if isinstance(check_res.get("audit"), dict) else {}
    audited_figures, incidental_figures = extract_figure_records(audit_dict)
    scoring = (
        score_answer_key(answer_entries, audited_figures, incidental_figures)
        if answer_entries is not None
        else None
    )

    payload = build_result_payload(
        workspace_id=args.workspace_id,
        user_id=args.user_id,
        draft_path=args.draft_path,
        backend=backend,
        check_res=check_res,
        elapsed_s=elapsed_s,
        cleared_sidecars=cleared_sidecars,
        scoring=scoring,
    )
    result_json_path.parent.mkdir(parents=True, exist_ok=True)
    result_json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    _print_console_summary(payload, result_json_path)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
