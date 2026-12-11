"""Chinese Markdown rendering for company knowledge documents and agent.md block (PK.1, PK.4, PK.6)."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from src.dalton.knowledge.paths import (
    AGENT_SUMMARY_END,
    AGENT_SUMMARY_START,
    AGENT_SUMMARY_START_PREFIX,
    RENDERED,
    render_header_comment,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

VERDICT_ZH: dict[str, str] = {
    "NO_CHANGE": "无变化",
    "THESIS_STRENGTHENED": "强化",
    "THESIS_WEAKENED": "削弱",
    "THESIS_BROKEN": "证伪",
    "NEW_THESIS": "新论点",
}

# DALTON-HOOK(payoff-assessment): verdict.payoff_assessment.reason 的人读标签，
# verdicts.md 渲染与 price_move 推送标题共用，枚举值不直接进面向用户的文字。
PAYOFF_REASON_ZH: dict[str, str] = {
    "price_crossed_band": "股价越过三情景或买点价带",
    "scenario_revised": "三情景估值假设已重算",
    "expectations_migrated": "Street 或买方预期明显移动",
    "catalyst_expired": "催化剂已兑现或过期",
    "protection_failed": "下行保护失效",
}

STAGE_ZH: dict[str, str] = {
    "onboarding": "入职迁移",
    "initial": "初步覆盖",
    "full": "完整覆盖中",
    "maintenance": "日常跟踪",
    "paused": "暂停覆盖",
}

ENUM_ZH: dict[str, dict[str, str]] = {
    "stance": {
        "long": "看多",
        "short": "看空",
        "neutral": "中性",
        "no_view": "暂不表态",
    },
    "conviction": {
        "high": "高",
        "medium": "中",
        "low": "低",
        "none": "无",
    },
    "confidence": {
        "high": "高",
        "medium": "中",
        "low": "低",
        "none": "无",
    },
    "quality": {
        "high": "高",
        "medium": "中",
        "low": "低",
    },
    "actionability": {
        "act_now": "立即行动",
        "wait_price": "等待买点",
        "wait_evidence": "等待证据",
        "pass": "暂不参与",
    },
    "binding_constraint": {
        "none": "无",
        "price": "价格",
        "evidence": "关键证据待验证",
        "timing": "催化剂时点",
        "downside_path": "下行路径风险",
        "implementation": "交易执行条件",
    },
    "position_suggestion": {
        "none": "不持仓",
        "starter": "观察仓",
        "core": "核心仓",
        "max": "重仓",
        "reduce": "减仓",
        "exit": "清仓",
    },
    "positioning": {
        "crowded_long": "多头拥挤",
        "balanced": "仓位均衡",
        "crowded_short": "空头拥挤",
        "unknown": "未知",
    },
    "breakeven_side": {
        "long": "做多",
        "short": "做空",
    },
    "breakeven_verdict": {
        "clearly_above": "显著高于门槛",
        "around": "在门槛附近",
        "below": "低于门槛",
        "cannot_judge": "无法判断",
    },
    "needs_financing": {
        "yes": "是",
        "no": "否",
        "true": "是",
        "false": "否",
        "unknown": "未知",
    },
    "anchor_source": {
        "closing_price": "收盘价",
        "intraday": "盘中价",
        "manual": "手动输入",
    },
    "state_name": {
        "bear": "Bear",
        "base": "Base",
        "bull": "Bull",
    },
    "figure_label": {
        "reported": "财报披露",
        "company_guidance": "公司指引",
        "consensus": "一致预期",
        "street_estimate": "卖方预估",
        "house_estimate": "我方预估",
        "research_judgement": "研究判断",
        "estimate": "估算",
        "assumption": "假设",
        "derived": "推算值",
        "market_implied": "市场隐含",
    },
    "pillar_status": {
        "untested": "待验证",
        "intact": "成立",
        "strengthening": "强化",
        "watch": "观察",
        "impaired": "受损",
        "broken": "证伪",
        "changed": "已变更",
        "retired": "已退役",
    },
    "pillar_priority": {
        "core": "核心",
        "supporting": "辅助",
    },
    "pillar_provenance": {
        "inherited": "迁移观点，待复核",
        "draft": "研究草稿",
        "approved": "已批准",
    },
    "source_type": {
        "filing": "监管财报",
        "company_release": "公司公告",
        "transcript": "业绩会转写",
        "broker_report": "卖方研报",
        "consensus": "一致预期",
        "official_data": "官方数据",
        "expert": "专家访谈",
        "news": "新闻线索",
        "model": "本方模型",
        "internal_note": "内部纪要",
        "legacy_thesis": "历史迁移",
        "market_color": "市场观察",
    },
    "signal": {
        "strongly_confirming": "强力验证",
        "confirming": "验证",
        "mildly_confirming": "小幅验证",
        "neutral": "中性",
        "mildly_weakening": "小幅削弱",
        "weakening": "削弱",
        "strongly_weakening": "严重削弱",
        "mixed": "多空交织",
        "invalidating": "证伪",
        "untested": "尚未检验",
    },
    "transmission": {
        "eps_only": "仅影响 EPS",
        "multiple_only": "仅影响估值倍数",
        "both": "同时影响 EPS 与估值倍数",
    },
    "response_shape": {
        "linear": "线性",
        "threshold": "阈值跳变",
        "lag": "时滞传导",
        "convex": "凸性加速",
        "concave": "凹性递减",
        "unknown": "待定",
    },
}


def zh_label(category: str, val: Any) -> str:
    """Translate an enum value in ``category`` to human-readable Chinese, falling back to ``val`` as-is."""
    if val is None:
        return ""
    if isinstance(val, bool):
        key = "true" if val else "false"
    else:
        key = str(val)
    mapping = ENUM_ZH.get(category)
    if mapping and key in mapping:
        return mapping[key]
    return str(val)


def format_breakeven_cell(row: dict[str, Any] | None, side: str = "long") -> str:
    """Format a breakeven row into human-readable Chinese for rendering."""
    if not isinstance(row, dict):
        return "—"
    disp = str(row.get("display") or "").strip()
    side_action = "做空" if side == "short" else "做多"
    state_label = "Bear" if side == "short" else "Bull"
    if disp == "该组合不可达":
        return f"这个 Base 权重下{side_action}无法达标"
    if disp in ("无需 bull 即达标", "无需 bear 即达标"):
        return f"无需 {state_label} 情景即达标"
    if disp.endswith("–该组合不可达"):
        prefix = disp[: -len("–该组合不可达")]
        for token in ("Bull >= ", "Bear >= "):
            if prefix.startswith(token):
                prefix = prefix[len(token) :]
                break
        return f"有利情况下 {state_label} 权重至少 {prefix}；最不利情况下这个 Base 权重{side_action}无法达标"
    if disp.startswith("Bull >= "):
        return "Bull 权重至少 " + disp[len("Bull >= ") :]
    if disp.startswith("Bear >= "):
        return "Bear 权重至少 " + disp[len("Bear >= ") :]
    return disp or "—"


def format_breakeven_verdicts(verdicts: list[dict[str, Any]] | None) -> str:
    """Format ``underwriting.breakeven_verdict`` items in Chinese without exposing raw enum tokens."""
    if not isinstance(verdicts, list) or not verdicts:
        return "—"
    parts: list[str] = []
    for bv in verdicts:
        if not isinstance(bv, dict):
            continue
        side_zh = zh_label("breakeven_side", bv.get("side"))
        verdict_zh = zh_label("breakeven_verdict", bv.get("verdict"))
        b_row = bv.get("b_row")
        b_prefix = (
            f"按 Base 权重 {round(float(b_row) * 100)}% 检验，"
            if isinstance(b_row, (int, float)) and not isinstance(b_row, bool)
            else ""
        )
        basis = str(bv.get("basis") or "").strip()
        parts.append(f"{side_zh}：{verdict_zh}（{b_prefix}{basis}）")
    return " ｜ ".join(parts) if parts else "—"


def format_thresholds(items: list[dict[str, Any]] | None, empty_text: str) -> str:
    """Format a pillar threshold list on a single line so template block tags never strip trailing newlines."""
    if not isinstance(items, list) or not items:
        return empty_text
    segs: list[str] = []
    for t in items:
        if not isinstance(t, dict):
            continue
        val_part = t.get("value") if "value" in t and t.get("value") is not None else (t.get("event_text") or "")
        unit_part = t.get("unit") or ""
        period_part = t.get("period") or ""
        segs.append(f"`{t.get('id') or ''}` {t.get('metric') or ''} {t.get('operator') or ''} {val_part} {unit_part} ({period_part})")
    return "；".join(segs) if segs else empty_text

MAX_AGENT_BLOCK_CHARS = 2500


def format_alert_lines(alerts: list[str] | None) -> str:
    """The single ``提示`` line's alert text exactly as ``agent_block.md.j2``
    renders it. Reconcile compares this against the managed block's current
    line to decide whether a rewrite is needed to SHOW or CLEAR alerts."""
    return "；".join(str(x) for x in alerts[:3] if x) if alerts else ""


@lru_cache(maxsize=1)
def _jinja_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )


def _format_iso(at: datetime | str | None) -> str:
    if isinstance(at, str) and at:
        return at
    if isinstance(at, datetime):
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        else:
            at = at.astimezone(timezone.utc)
        return at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _trunc(text: str | None, max_len: int = 80) -> str:
    if not text:
        return ""
    s = " ".join(str(text).split())
    if len(s) <= max_len:
        return s
    return s[: max_len - 1] + "…"


def _fmt_num(val: Any) -> str:
    if val is None or isinstance(val, bool):
        return "?"
    try:
        f = float(val)
    except (TypeError, ValueError):
        return str(val)
    if abs(f - round(f)) <= 1e-6:
        return str(int(round(f)))
    return f"{f:.2f}".rstrip("0").rstrip(".")


def _format_odds_card_line(
    thesis_doc: dict[str, Any],
    *,
    current_price: float | None = None,
    now_date: str | None = None,
) -> str:
    uw = thesis_doc.get("underwriting")
    if not isinstance(uw, dict):
        return ""
    from src.dalton.knowledge.scenario_math import evaluate_underwriting

    eval_res = evaluate_underwriting(
        thesis_doc,
        current_price=current_price,
        now_date=now_date,
    )
    anchor = uw.get("anchor") if isinstance(uw.get("anchor"), dict) else {}
    p0_str = _fmt_num(anchor.get("price"))
    p_at = str(anchor.get("price_at") or "")[:10]
    anchor_seg = f"基准股价 {p0_str}（{p_at}）" if p_at else f"基准股价 {p0_str}"

    states = eval_res.get("states") or {}
    state_parts: list[str] = []
    for label, key in (("Bear", "bear"), ("Base", "base"), ("Bull", "bull")):
        st = states.get(key)
        if isinstance(st, dict) and isinstance(st.get("price"), dict):
            pr = st["price"]
            eps_b = st.get("eps")
            mult_b = st.get("multiple")
            if isinstance(eps_b, dict) and isinstance(mult_b, dict):
                eps_str = (
                    _fmt_num(eps_b.get("lo"))
                    if abs(float(eps_b["lo"]) - float(eps_b["hi"])) <= 1e-6
                    else f"{_fmt_num(eps_b.get('lo'))}–{_fmt_num(eps_b.get('hi'))}"
                )
                mult_str = (
                    f"{_fmt_num(mult_b.get('lo'))}x"
                    if abs(float(mult_b["lo"]) - float(mult_b["hi"])) <= 1e-6
                    else f"{_fmt_num(mult_b.get('lo'))}–{_fmt_num(mult_b.get('hi'))}x"
                )
                state_parts.append(
                    f"{label} {_fmt_num(pr.get('lo'))}–{_fmt_num(pr.get('hi'))}（EPS {eps_str}×{mult_str}）"
                )
            else:
                state_parts.append(f"{label} {_fmt_num(pr.get('lo'))}–{_fmt_num(pr.get('hi'))}")
    states_seg = " / ".join(state_parts) if state_parts else "三情景待定"

    hv = thesis_doc.get("house_view") if isinstance(thesis_doc.get("house_view"), dict) else {}
    stance = str(hv.get("stance") or "long")
    wb = uw.get("weight_bounds") if isinstance(uw.get("weight_bounds"), dict) else None
    bv_list = uw.get("breakeven_verdict") if isinstance(uw.get("breakeven_verdict"), list) else []

    def _format_side_seg(side_k: str) -> str:
        side_weight_label = "Bear 权重" if side_k == "short" else "Bull 权重"
        wb_key = "bear" if side_k == "short" else "bull"
        short_note = (
            (eval_res.get("hurdles") or {}).get("short_cost_note")
            if side_k == "short"
            else None
        )
        note_suffix = f"；{short_note}" if short_note else ""
        be_rows = (eval_res.get("breakeven") or {}).get(side_k) or []
        row_25 = next((r for r in be_rows if abs(float(r.get("b", 0.0)) - 0.25) <= 1e-6), None)
        row_50 = next((r for r in be_rows if abs(float(r.get("b", 0.0)) - 0.50) <= 1e-6), None)
        if row_50 is not None and row_25 is not None:
            req_part = (
                f"达标所需{side_weight_label}（给定 Base 权重{note_suffix}）：Base 50% 时需 {format_breakeven_cell(row_50, side_k)}；"
                f"Base 25% 时需 {format_breakeven_cell(row_25, side_k)}"
            )
        elif row_50 is not None:
            req_part = f"达标所需{side_weight_label}（Base 50%{note_suffix}）：需 {format_breakeven_cell(row_50, side_k)}"
        else:
            req_part = f"达标所需{side_weight_label}待算"

        bv_match = next(
            (b for b in bv_list if isinstance(b, dict) and b.get("side") == side_k),
            bv_list[0] if bv_list and isinstance(bv_list[0], dict) else {},
        )
        verdict_word = bv_match.get("verdict") or "unknown"
        verdict_zh = zh_label("breakeven_verdict", verdict_word)
        if isinstance(wb, dict) and isinstance(wb.get(wb_key), dict):
            wb_side = wb[wb_key]
            w_lo = round(float(wb_side.get("lo", 0.0)) * 100.0)
            w_hi = round(float(wb_side.get("hi", 0.0)) * 100.0)
            wb_part = f"我方给 {side_weight_label} {w_lo}%–{w_hi}% → {verdict_zh}"
        else:
            wb_part = f"赔率是否达标：{verdict_zh}"
        return f"{req_part}｜{wb_part}"

    if stance == "neutral":
        be_seg = f"做多（{_format_side_seg('long')}）；做空（{_format_side_seg('short')}）"
    elif stance == "short":
        be_seg = _format_side_seg("short")
    else:
        be_seg = _format_side_seg("long")

    prot = uw.get("protection") if isinstance(uw.get("protection"), dict) else {}
    surv = prot.get("survival")
    nf = (
        surv.get("needs_financing")
        if isinstance(surv, dict) and surv.get("needs_financing") is not None
        else prot.get("needs_financing")
    )
    if nf is None:
        nf = "unknown"
    nf_zh = zh_label("needs_financing", nf)
    val_obj = prot.get("value")
    v_range = (
        val_obj.get("value_range")
        if isinstance(val_obj, dict) and isinstance(val_obj.get("value_range"), dict)
        else (prot.get("value_range") if isinstance(prot.get("value_range"), dict) else {})
    )
    prot_seg = (
        f"下行保护 {_fmt_num(v_range.get('lo'))}–{_fmt_num(v_range.get('hi'))}（依赖外部融资：{nf_zh}）"
        if "lo" in v_range and "hi" in v_range
        else f"下行保护（依赖外部融资：{nf_zh}）"
    )

    parts = [anchor_seg, states_seg, be_seg, prot_seg]
    staleness = eval_res.get("staleness") or {}
    if staleness.get("is_stale"):
        parts.append("需要重估")
    return "｜".join(parts)


def render_document_md(
    doc_key: str,
    doc: dict[str, Any],
    *,
    version_no: int = 1,
    at: datetime | str | None = None,
    ticker: str = "",
    current_price: float | None = None,
    now_date: str | None = None,
) -> str | None:
    """Render ``data/<doc_key>.json`` into its human-readable ``<doc_key>.md``."""
    if doc_key not in RENDERED:
        return None
    at_iso = _format_iso(at or doc.get("as_of"))
    header = render_header_comment(doc_key, version_no, at_iso)
    tmpl = _jinja_env().get_template(f"{doc_key}.md.j2")
    eff_ticker = ticker or str(doc.get("ticker") or "").strip() or doc_key.upper()
    underwriting_eval: dict[str, Any] | None = None
    if doc_key == "thesis" and isinstance(doc.get("underwriting"), dict):
        from src.dalton.knowledge.scenario_math import evaluate_underwriting

        underwriting_eval = evaluate_underwriting(
            doc,
            current_price=current_price,
            now_date=now_date,
        )
    rendered = tmpl.render(
        header_comment=header,
        ticker=eff_ticker,
        doc=doc,
        verdict_zh=VERDICT_ZH,
        underwriting_eval=underwriting_eval,
        zh=zh_label,
        format_breakeven_cell=format_breakeven_cell,
        format_breakeven_verdicts=format_breakeven_verdicts,
        format_thresholds=format_thresholds,
    )
    if not rendered.endswith("\n"):
        rendered += "\n"
    return rendered


def _clean_md_inline(text: Any) -> str:
    return " ".join(str(text or "").replace("|", "｜").split())


def format_director_proxy_label(item: dict[str, Any]) -> str:
    """Return the director-proxy badge for a verdict entry, or ``""`` when not proxied."""
    proxy = item.get("proxy_from")
    is_proxy = item.get("origin_type") == "director_proxy" or isinstance(proxy, dict)
    if not is_proxy:
        return ""
    if not isinstance(proxy, dict):
        return "研究总监代写"
    ws_label = _clean_md_inline(
        proxy.get("workspace_name") or proxy.get("workspace_id") or ""
    )
    auto_label = _clean_md_inline(
        proxy.get("automation_name") or proxy.get("automation_id") or ""
    )
    if ws_label and auto_label:
        return f"研究总监代写 · 来自{ws_label}的{auto_label}"
    if ws_label:
        return f"研究总监代写 · 来自{ws_label}"
    if auto_label:
        return f"研究总监代写 · 来自{auto_label}"
    return "研究总监代写"


def render_verdicts_md(
    verdicts: list[dict[str, Any]],
    *,
    ticker: str = "",
    rendered_at: datetime | str | None = None,
) -> str:
    """Render ``verdicts.md`` for the most recent 60 verdicts."""
    recent = verdicts[:60]
    normalized: list[dict[str, Any]] = []
    for row in recent:
        if "payload" in row and isinstance(row["payload"], dict):
            item = dict(row["payload"])
            item.setdefault("id", row.get("verdict_id"))
            item.setdefault("verdict", row.get("word"))
            item.setdefault("at", _format_iso(row.get("verdict_at")))
            if row.get("origin_type") is not None:
                item.setdefault("origin_type", row.get("origin_type"))
        else:
            item = dict(row)
        item["director_proxy_label"] = format_director_proxy_label(item)
        normalized.append(item)
    tmpl = _jinja_env().get_template("verdicts.md.j2")
    out = tmpl.render(
        ticker=ticker or "COMPANY",
        verdicts=normalized,
        verdict_zh=VERDICT_ZH,
        payoff_reason_zh=PAYOFF_REASON_ZH,
        rendered_at=_format_iso(rendered_at),
    )
    return out if out.endswith("\n") else out + "\n"


def render_published_index_md(
    publications: list[dict[str, Any]],
    *,
    ticker: str = "",
    rendered_at: datetime | str | None = None,
) -> str:
    """Render ``published/INDEX.md`` from ``dalton_publications`` rows."""
    tmpl = _jinja_env().get_template("published_index.md.j2")
    out = tmpl.render(
        ticker=ticker or "COMPANY",
        publications=publications,
        rendered_at=_format_iso(rendered_at),
    )
    return out if out.endswith("\n") else out + "\n"


def render_agent_block(
    *,
    ticker: str,
    company_doc: dict[str, Any] | None = None,
    sector_doc: dict[str, Any] | None = None,
    thesis_doc: dict[str, Any] | None = None,
    thesis_version_no: int | None = None,
    debate_doc: dict[str, Any] | None = None,
    agenda_doc: dict[str, Any] | None = None,
    models_doc: dict[str, Any] | None = None,
    last_verdict: dict[str, Any] | None = None,
    alerts: list[str] | None = None,
    current_price: float | None = None,
    now_date: str | None = None,
) -> str:
    """Render the managed block inside ``agent.md`` (guaranteed <= 2,500 chars, PK.6).

    ``sector_doc`` (sector profile, P1) switches the header and file index to
    the sector subject: no ticker, no coverage tier, no management.md. Without
    it the company rendering is byte-identical to the pre-sector block.
    """
    c = company_doc or {}
    t = thesis_doc or {}
    d = debate_doc or {}
    a = agenda_doc or {}
    m = models_doc or {}
    s = sector_doc or {}

    model_current = (
        f"当前 {m['current']}" if isinstance(m, dict) and m.get("current") else "暂无正式模型"
    )
    model_seg = f"model/（{model_current}）"

    if s:
        name = s.get("name_zh") or s.get("name") or "行业工作区"
        stage = STAGE_ZH.get(str(s.get("coverage_stage") or ""), s.get("coverage_stage") or "覆盖中")
        header_title = f"{name}（行业 · {stage}）"
        files_line = (
            f"sector.md · thesis.md · debate.md · drivers.md · lessons.md · agenda.md · "
            f"verdicts.md · {model_seg}· published/INDEX.md"
        )
    else:
        eff_ticker = str(c.get("ticker") or ticker or "COMPANY").upper()
        name = c.get("name") or eff_ticker
        tier = str(c.get("coverage_tier") or "core").capitalize()
        stage = STAGE_ZH.get(str(c.get("coverage_stage") or ""), c.get("coverage_stage") or "覆盖中")
        header_title = f"{eff_ticker}（{name} · {tier}，{stage}）"
        files_line = (
            f"thesis.md · debate.md · drivers.md · management.md · lessons.md · agenda.md · "
            f"verdicts.md · {model_seg}· published/INDEX.md"
        )

    one_liner = _trunc(t.get("one_liner") or c.get("one_liner") or "待初始化", 110)
    hv = t.get("house_view") or {}
    hv_stance = hv.get("stance") or "no_view"
    hv_conv = hv.get("conviction") or "none"
    hv_act = hv.get("actionability")
    stance_zh = zh_label("stance", hv_stance)
    conv_zh = zh_label("conviction", hv_conv)
    v_str = f"v{thesis_version_no}" if thesis_version_no else "v1"
    as_of_date = str(t.get("as_of") or "")[:10]
    ver_meta = f"{v_str}，{as_of_date}" if as_of_date else v_str
    if hv_act:
        act_zh = zh_label("actionability", hv_act)
        hm = hv.get("horizon_months")
        hm_seg = f"{hm} 个月，" if hm is not None else ""
        bc = hv.get("binding_constraint") or "none"
        bc_zh = zh_label("binding_constraint", bc)
        bc_txt = _trunc(hv.get("binding_constraint_text"), 36)
        bc_seg = (
            "无制约"
            if bc == "none" and not bc_txt
            else (f"受限于{bc_zh}：{bc_txt}" if bc_txt else f"受限于{bc_zh}")
        )
        one_liner_line = (
            f"{one_liner}；我方观点：{stance_zh} / 置信度{conv_zh} / {act_zh}"
            f"（{hm_seg}{bc_seg}，{ver_meta}）。"
        )
    else:
        one_liner_line = f"{one_liner}；我方观点：{stance_zh} / 置信度{conv_zh}（{ver_meta}）。"

    odds_card_line = _format_odds_card_line(
        t,
        current_price=current_price,
        now_date=now_date,
    )

    official = t.get("official")
    if isinstance(official, dict) and official.get("version_no"):
        off_date = str(official.get("approved_at") or "")[:10]
        approved_by = official.get("approved_by") or "PM"
        pub_id = str(official.get("publication_id") or "")[:8]
        date_prefix = f"{off_date} " if off_date else ""
        pub_suffix = f"（publication {pub_id}）" if pub_id else ""
        official_line = f"thesis v{official['version_no']}，{date_prefix}{approved_by} 批准{pub_suffix}"
        if t.get("underwriting") is not None or hv_act is not None:
            off_hv = official.get("house_view") if isinstance(official.get("house_view"), dict) else {}
            off_uw = official.get("underwriting")
            if off_hv.get("actionability") != hv_act or off_uw != t.get("underwriting"):
                official_line += "｜草稿较正式版有改动（待重新审批发布）"
    else:
        official_line = "尚未发布正式版本（迁移观点或研究草稿，待复核）"

    agg_status = t.get("aggregate_status") or "untested"
    pillar_parts = [f"aggregate {agg_status}"]
    for p in (t.get("pillars") or [])[:5]:
        if isinstance(p, dict):
            p_tokens = [str(x) for x in (p.get("id") or "?", p.get("status")) if x]
            if p_tokens:
                pillar_parts.append(" ".join(p_tokens))
    thesis_status_line = "｜".join(pillar_parts)

    debate_parts: list[str] = []
    for db_item in (d.get("debates") or [])[:3]:
        if isinstance(db_item, dict):
            mv = db_item.get("my_view") or {}
            d_head = " ".join(
                str(x)
                for x in (db_item.get("id") or "D?", _trunc(db_item.get("variable"), 28))
                if x
            )
            view_tokens = [str(x) for x in (mv.get("side"), mv.get("confidence")) if x]
            view_suffix = f"（我方：{'/'.join(view_tokens)}）" if view_tokens else ""
            debate_parts.append(f"{d_head}{view_suffix}")
    debates_line = "｜".join(debate_parts) if debate_parts else "暂无"

    pending_vals = [
        v
        for v in (a.get("next_validations") or [])
        if isinstance(v, dict) and v.get("status") == "pending"
    ]
    next_validation: dict[str, str] | None = None
    if pending_vals:
        v0 = pending_vals[0]
        v_id = str(v0.get("id") or "V?")
        v_due = str(v0.get("due") or "").strip()
        v_what = _trunc(v0.get("what"), 45)
        v_exp = _trunc(v0.get("expected"), 45)
        next_validation = {
            "id": v_id,
            "due": v_due,
            "what": v_what,
            "expected": v_exp,
        }
        head_parts = [x for x in (v_id, v_due, v_what) if x]
        next_validation_line = " ".join(head_parts) + (f"：{v_exp}" if v_exp else "")
    else:
        next_validation_line = "暂无待验证项"

    lv = last_verdict or a.get("last_verdict")
    last_verdict_item: dict[str, str] | None = None
    if isinstance(lv, dict) and (lv.get("verdict_id") or lv.get("id")):
        vid = str(lv.get("verdict_id") or lv.get("id"))
        word = str(lv.get("word") or lv.get("verdict") or "NO_CHANGE")
        w_zh = VERDICT_ZH.get(word, word) or ""
        ev_text = _trunc(lv.get("event") or "", 45)
        last_verdict_item = {
            "id": vid,
            "word_zh": w_zh,
            "event": ev_text,
        }
        last_verdict_line = (
            " ".join(x for x in (vid, w_zh) if x)
            + (f"（{ev_text}）" if ev_text else "")
        )
    else:
        last_verdict_line = "暂无"

    waiting_handoffs = [
        h
        for h in (a.get("pm_handoffs") or [])
        if isinstance(h, dict) and h.get("status") == "waiting"
    ]
    if waiting_handoffs:
        waiting_pm_line = "｜".join(
            " ".join(x for x in (str(h.get("id") or "H?"), _trunc(h.get("what"), 40)) if x)
            for h in waiting_handoffs[:3]
        )
    else:
        waiting_pm_line = ""

    alert_lines = format_alert_lines(alerts)

    tmpl = _jinja_env().get_template("agent_block.md.j2")
    rendered = tmpl.render(
        header_title=header_title,
        one_liner_line=one_liner_line,
        odds_card_line=odds_card_line,
        official_line=official_line,
        thesis_status_line=thesis_status_line,
        debates_line=debates_line,
        next_validation=next_validation,
        next_validation_line=next_validation_line,
        last_verdict_item=last_verdict_item,
        last_verdict_line=last_verdict_line,
        waiting_pm_line=waiting_pm_line,
        model_current=model_current,
        files_line=files_line,
        alert_lines=alert_lines,
    ).strip()

    if len(rendered) > MAX_AGENT_BLOCK_CHARS:
        # Ensure hard cap <= 2,500 chars while keeping closing marker intact
        body = rendered[: MAX_AGENT_BLOCK_CHARS - len(AGENT_SUMMARY_END) - 10].rstrip()
        rendered = f"{body}\n{AGENT_SUMMARY_END}"

    return rendered


_BLOCK_PATTERN = re.compile(
    r"<!--\s*dalton:summary:start.*?-->.*?<!--\s*dalton:summary:end\s*-->",
    re.DOTALL,
)


def update_agent_md_block(
    existing_agent_md: str | None,
    rendered_block: str,
) -> str:
    """Replace only the managed block inside ``agent.md``, preserving all outside text."""
    block = rendered_block.strip()
    if not block.startswith(AGENT_SUMMARY_START_PREFIX):
        block = f"{AGENT_SUMMARY_START}\n{block}"
    if not block.endswith(AGENT_SUMMARY_END):
        block = f"{block}\n{AGENT_SUMMARY_END}"

    if not existing_agent_md or not existing_agent_md.strip():
        return block + "\n"

    if _BLOCK_PATTERN.search(existing_agent_md):
        updated = _BLOCK_PATTERN.sub(lambda _: block, existing_agent_md, count=1)
        return updated if updated.endswith("\n") else updated + "\n"

    return f"{block}\n\n{existing_agent_md.lstrip()}"
