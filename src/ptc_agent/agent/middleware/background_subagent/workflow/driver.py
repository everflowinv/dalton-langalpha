"""Server-side driver and host bridge for QuickJS workflow runs."""

from __future__ import annotations

import asyncio
import hashlib  # DALTON-HOOK(workflow-attach-files)
import json
import posixpath  # DALTON-HOOK(workflow-attach-files)
import re  # DALTON-HOOK(workflow-attach-files)
import time
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

import structlog

from ptc_agent.agent.middleware.background_subagent.dispatch import SubagentDispatcher
from ptc_agent.core.paths import WorkspaceLayout
from ptc_agent.core.project_context import ProjectContext, set_project
from ptc_agent.agent.middleware.background_subagent.outcomes import (
    is_time_limit_cancel,
)
from ptc_agent.agent.middleware.background_subagent.registry import (
    BackgroundTask,
    BackgroundTaskRegistry,
)
from ptc_agent.agent.middleware.background_subagent.tools import extract_result_content
from ptc_agent.agent.middleware.background_subagent.workflow.emitter import (
    WORKFLOW_CHILD_STATUSES,
    WorkflowChildStatus,
    WorkflowEmitter,
    WorkflowRunStatus,
    truncate_to_bytes,
)
from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
    WorkflowHostError,
    WorkflowUsageError,
    WorkflowLimits,
    WorkflowMeta,
    WorkflowOutcome,
    run_workflow_script,
)
from ptc_agent.agent.middleware.background_subagent.workflow.ui_snapshot import (
    persist_task_result,
)
from ptc_agent.agent.middleware.background_subagent.workflow.validation import (
    DispatchValidationError,
    check_prompt_cap,
    compose_child_prompt,
    parse_schema_result,
    validate_dispatch,
)
from src.config.models import WorkflowOrchestrationConfig
from src.server.utils.error_sanitization import sanitize_error_text

# DALTON-HOOK(workflow-journal): the run journal, resume replay and progress
# marker live in the Dalton-owned module; the driver only records around its
# own dispatches. `engine_safe` normalizes empty strings at the QuickJS
# boundary (see its docstring for the marshal deadlock it prevents).
from src.dalton.workflows.journal import (
    WorkflowJournal,
    artifact_records,
    digest_paths,
    engine_safe,
    missing_declared_artifacts,
)
# DALTON-HOOK(modeling-lock): per-workspace modeling lock helpers owned by
# Dalton; driver enforces acquisition for direct callers, runs short-lease
# heartbeat, binds server run context, and confirms writer exit before release.
from src.dalton.workflows.modeling_lock import (
    MODELING_WORKFLOWS,
    ModelingLockBusy,
    ModelingLockHeartbeat,
    acquire_modeling_lock,
    bind_script_run_context,
    confirm_modeling_writers_exited,
    modeling_lock_ttl,
    needs_modeling_lock,
    release_modeling_lock,
    resolve_workflow_progress_path,
)

logger = structlog.get_logger(__name__)

# The per-child record is a workspace file rather than a UI frame, so it keeps
# more of the failure than the 500-byte SSE clip — bounded all the same, since
# the text is an upstream exception sized by nothing we control.
_RECORD_ERROR_BYTES = 4000
# How long a timed-out child's writer gets to finish unwinding before this run
# reads its usage. Generous for an already-cancelled task, and the cost of
# overrunning it is a token count, never a stuck run.
_CANCEL_SETTLE_TIMEOUT = 5.0


def run_dir(short_thread_id: str, run_task_id: str) -> str:
    """A run's artifact directory — the launch-time snapshot and the driver's
    own writes have to land in the same place."""
    return WorkspaceLayout.thread_subdir(short_thread_id, "workflows", run_task_id)


@dataclass(kw_only=True)
class WorkflowRunSpec:
    """Everything a driver needs, captured at RunWorkflow call time."""

    run_task: BackgroundTask
    registry: BackgroundTaskRegistry
    dispatcher: SubagentDispatcher
    backend: Any
    # The run's graph checkpointer (the writer-guard's session-bound saver on
    # fenced deployments) — the terminal ui snapshot writes through it so the
    # namespace fence applies to the snapshot too. None = no persistence.
    checkpointer: Any = None
    thread_id: str
    short_thread_id: str
    script: str
    meta: WorkflowMeta
    script_args: Any = None
    # Where the script came from: 'inline' | 'file' | 'saved' | 'builtin'.
    source: str = "inline"
    base_configurable: dict[str, Any] = field(default_factory=dict)
    caps: WorkflowOrchestrationConfig = field(
        default_factory=WorkflowOrchestrationConfig
    )
    # The launching turn's project, captured here rather than read in ``run``:
    # the driver's task may be created before the project is bound, and a task
    # only inherits the context that existed when it was created.
    project: ProjectContext | None = None
    # DALTON-HOOK(workflow-resume): the artifact directory of a previous run
    # whose per-dispatch journal this run replays from — a dispatch whose
    # label, prompt hash and declared-artifact hashes all still match returns
    # the recorded result instead of dispatching a child again.
    journal_source: str | None = None
    # DALTON-HOOK(workflow-resume): workspace-relative progress marker the
    # driver keeps current (``{workflow, run_id, phases, status}``), so the
    # launching skill can find an interrupted run and resume it. Resolved
    # from ``params.progress_path`` at launch.
    progress_path: str | None = None
    # DALTON-HOOK(modeling-lock): whether RunWorkflow already acquired the
    # workspace modeling lock on behalf of this run.
    modeling_lock_held: bool = False


class WorkflowRunError(RuntimeError):
    """Terminal workflow failure; raised from ``run()`` so the writer
    wrapper (``_run_background_task``) records the run as an error."""


@dataclass
class _Terminal:
    """A finished script, normalized: ``summary`` on success, ``error`` on
    failure. Every arm of ``run()`` produces one, so the settle tail below
    them runs once and reads the same way for every exit."""

    summary: str = ""
    result_preview: str | None = None
    error: str | None = None
    error_code: str | None = None


@dataclass(kw_only=True)
class _ChildRun:
    """One dispatched child, from admission to record.

    The single description of a child: every arm below mutates this in place,
    so the script's ``agent()`` return and the on-disk record are two views of
    one object rather than two shapes assembled from the same locals.
    """

    seq: int
    label: str
    phase: str | None
    subagent_type: str
    started_at: float
    # One clock read serves the frame and the record, which otherwise disagree
    # about how long the child took by however long the frame's emit blocked.
    ended_at: float = 0.0
    task: BackgroundTask | None = None
    status: WorkflowChildStatus = "error"
    content: str | None = None
    error: str | None = None
    parsed: Any = None
    schema_valid: bool | None = None
    truncated: bool = False
    tokens_used: int = 0
    # DALTON-HOOK(workflow-journal): artifacts the child's own files/file
    # declared that are missing or empty on disk — set only on an otherwise
    # ok child, where it means the dispatch is partial, not done (R3a #5).
    partial_artifacts: list[str] = field(default_factory=list)
    # DALTON-HOOK(workflow-attach-files): read-only workspace files injected
    # into the child prompt with SHA-256 digests and truncation metadata.
    attached_files: list[dict[str, Any]] = field(default_factory=list)
    # DALTON-HOOK(subagent-quota-fallback): tracks whether this child already
    # spent its single allowed $0 subscription-pool model switch (pre-dispatch or runtime).
    quota_fallback_used: bool = False
    # DALTON-HOOK(subagent-cross-family-reviewer): actual effective model name
    # that executed this child (reflects any pre-dispatch/runtime fallback or override).
    actual_model: str | None = None
    # DALTON-HOOK(subagent-actual-model): confirmed final executed model record
    # (None when no model call ever completed on this child).
    final_model: dict[str, Any] | None = None

    @property
    def duration_s(self) -> float:
        return round(self.ended_at - self.started_at, 1)

    def to_record(self) -> dict[str, Any]:
        task_id = self.task.task_id if self.task else None
        # The error travels the same sanitize-then-clip path the UI frame takes
        # (clipping first could split a credential and leave a fragment the
        # pattern misses). This record is a file in the agent's workspace, so
        # an upstream exception carrying a token must not land verbatim.
        error = self.error
        if error:
            error = truncate_to_bytes(sanitize_error_text(error), _RECORD_ERROR_BYTES)[0]
        return {
            "seq": self.seq,
            "task_id": task_id,
            "label": self.label,
            "subagent_type": self.subagent_type,
            "phase": self.phase,
            "status": self.status,
            "result": self.content,
            "result_json": self.parsed,
            "schema_valid": self.schema_valid,
            # DALTON-HOOK(workflow-journal): named here so the run's own
            # record says which declared deliverables are missing or empty.
            "partial_artifacts": list(self.partial_artifacts),
            # DALTON-HOOK(workflow-attach-files): metadata for injected attachments.
            **({"attached_files": list(self.attached_files)} if self.attached_files else {}),
            # DALTON-HOOK(subagent-actual-model): persist confirmed final executed model on child record.
            **({"final_model": self.final_model} if self.final_model else {}),
            "error": error,
            "truncated": self.truncated,
            "full_result_ref": {"task_id": task_id} if task_id else None,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_s": self.duration_s,
        }


# DALTON-HOOK(workflow-attach-files): read-only workspace attachment loader
# with deterministic budget enforcement, diff-detail section preservation, and
# 70%/30% head/tail fallback truncation for non-diff attachments.
_ATTACH_RETRY_RESERVE_CHARS = 2000
_DIFF_SECTION_HEADING_RE = re.compile(
    r"(?:差异明细|POSSIBLE_MISMATCH|待核对差异|超阈值差异|核心指标对比)",
    re.IGNORECASE,
)
_MD_SUBHEADING_RE = re.compile(r"^#{2,4}\s+(.+)$")
_AUDIT_SUMMARY_LINE_RE = re.compile(r"^\s*[-*]\s*\*\*核验汇总\*\*")
_MD_TABLE_SEP_LINE_RE = re.compile(r"^\s*\|[\s|:\-—–]+\|\s*$")


def _split_diff_attachment(content: str) -> dict[str, Any] | None:
    """Identify protected diff-detail sections or ``POSSIBLE_MISMATCH`` rows in an attachment."""
    lines = content.splitlines(keepends=True)
    if not lines:
        return None

    # Mode 1: explicit Markdown subsections (## / ### / ####) where at least one is a diff-detail section
    preamble_lines: list[str] = []
    sections: list[dict[str, Any]] = []
    cur_sec: dict[str, Any] | None = None
    for ln in lines:
        m = _MD_SUBHEADING_RE.match(ln.strip())
        if m:
            if cur_sec is not None:
                sections.append(cur_sec)
            title = m.group(1).strip()
            cur_sec = {
                "title": title,
                "heading": ln.strip(),
                "lines": [ln],
                "is_diff": bool(_DIFF_SECTION_HEADING_RE.search(title)),
            }
        elif cur_sec is not None:
            cur_sec["lines"].append(ln)
        else:
            preamble_lines.append(ln)
    if cur_sec is not None:
        sections.append(cur_sec)

    if any(s["is_diff"] for s in sections):
        preamble = "".join(preamble_lines)
        for s in sections:
            s["text"] = "".join(s["lines"])
        # Also protect any standalone POSSIBLE_MISMATCH lines inside non-diff sections if not already covered
        diff_text_combined = "".join(s["text"] for s in sections if s["is_diff"])
        extra_pm_lines: list[str] = []
        for s in sections:
            if s["is_diff"]:
                continue
            for ln in s["lines"][1:]:
                if (
                    "POSSIBLE_MISMATCH" in ln
                    and not _AUDIT_SUMMARY_LINE_RE.match(ln)
                    and ln.strip()
                    and ln.strip() not in diff_text_combined
                ):
                    extra_pm_lines.append(ln)
        return {
            "mode": "sections",
            "preamble": preamble,
            "sections": sections,
            "extra_pm_lines": extra_pm_lines,
        }

    # Mode 2: no dedicated diff heading, but body contains POSSIBLE_MISMATCH table rows or list items
    pm_indices = [
        idx
        for idx, ln in enumerate(lines)
        if "POSSIBLE_MISMATCH" in ln and not _AUDIT_SUMMARY_LINE_RE.match(ln)
    ]
    if not pm_indices:
        return None

    # Locate header block: everything up to table header + separator (if present before first PM row),
    # or leading non-data header lines before the first table/bullet body row.
    header_end = 0
    for idx, ln in enumerate(lines):
        if _MD_TABLE_SEP_LINE_RE.match(ln):
            header_end = idx + 1
            break
    if header_end == 0:
        first_pm = pm_indices[0]
        for idx in range(first_pm):
            if lines[idx].lstrip().startswith(("#", "- **", "* **")) or not lines[idx].strip():
                header_end = idx + 1
            else:
                break

    header_lines = lines[:header_end]
    body_lines = lines[header_end:]
    pm_set = {i - header_end for i in pm_indices if i >= header_end}
    if not pm_set:
        return None
    return {
        "mode": "rows",
        "header": "".join(header_lines),
        "body_lines": body_lines,
        "pm_indices": sorted(pm_set),
    }


def _protected_attachment_min_chars(path: str, content: str) -> int:
    """Minimum character reservation needed to preserve complete diff-detail content and notice."""
    spec = _split_diff_attachment(content)
    if spec is None:
        return 0
    notice_pad = len(path) + 220
    if spec["mode"] == "sections":
        diff_len = sum(len(s["text"]) for s in spec["sections"] if s["is_diff"])
        extra_len = sum(len(ln) for ln in spec["extra_pm_lines"])
        return min(len(content), len(spec["preamble"]) + diff_len + extra_len + notice_pad)
    pm_len = sum(len(spec["body_lines"][i]) for i in spec["pm_indices"])
    return min(len(content), len(spec["header"]) + pm_len + notice_pad)


def _truncate_attachment_body(
    path: str, content: str, quota: int
) -> tuple[str, bool, list[str], bool]:
    """Truncate ``content`` within ``quota`` chars.

    When diff-detail sections or ``POSSIBLE_MISMATCH`` rows are present, preserves them
    completely and truncates ONLY other paragraphs/rows with an explicit notice naming
    the truncated parts. Otherwise keeps 70% head + 30% tail.

    Returns ``(body_text, was_truncated, truncated_sections, diff_details_preserved)``.
    """
    orig_len = len(content)
    spec = _split_diff_attachment(content)
    if orig_len <= quota:
        return content, False, [], bool(spec is not None)

    if spec is not None and spec["mode"] == "sections":
        preamble = spec["preamble"]
        sections = spec["sections"]
        extra_pm_block = "".join(spec["extra_pm_lines"])
        diff_len = sum(len(s["text"]) for s in sections if s["is_diff"]) + len(extra_pm_block)

        def _notice_for(trunc_names: list[str], omitted_chars: int) -> str:
            names_str = "、".join(trunc_names) if trunc_names else "其余非差异段落"
            return (
                f"\n...[附件 {path} 已按 max_prompt_chars 截断：差异明细段已完整保留；"
                f"被截断部分：{names_str}（原长 {orig_len} 字符，省略 {max(0, omitted_chars)} 字符）]...\n"
            )

        all_other_names = [s["title"] for s in sections if not s["is_diff"]]
        probe_notice = _notice_for(all_other_names, orig_len)
        eff_preamble = preamble
        if len(eff_preamble) + diff_len + len(probe_notice) > quota:
            # Keep diff sections intact first; trim preamble only if needed
            pre_cap = max(0, quota - diff_len - len(probe_notice))
            eff_preamble = preamble[:pre_cap]

        if diff_len + len(probe_notice) <= quota:
            other_budget = max(0, quota - len(eff_preamble) - diff_len - len(probe_notice))
            out_parts: list[str] = [eff_preamble] if eff_preamble else []
            truncated_names: list[str] = []
            used_other = 0
            for s in sections:
                if s["is_diff"]:
                    out_parts.append(s["text"])
                    continue
                stxt = s["text"]
                rem = other_budget - used_other
                if len(stxt) <= rem:
                    out_parts.append(stxt)
                    used_other += len(stxt)
                else:
                    truncated_names.append(s["title"])
                    if rem > len(s["heading"]) + 16:
                        out_parts.append(stxt[:rem])
                        used_other += rem
            if extra_pm_block:
                out_parts.append(extra_pm_block)
            if not truncated_names and len(eff_preamble) < len(preamble):
                truncated_names.append("报告头摘要")
            kept_body_len = sum(len(p) for p in out_parts)
            notice = _notice_for(truncated_names, orig_len - kept_body_len)
            final_text = "".join(out_parts) + notice
            # Trim non-diff portion if exact notice length slightly exceeded quota
            if len(final_text) > quota and truncated_names:
                out_strict: list[str] = [eff_preamble] if eff_preamble else []
                for s in sections:
                    if s["is_diff"]:
                        out_strict.append(s["text"])
                if extra_pm_block:
                    out_strict.append(extra_pm_block)
                notice = _notice_for(all_other_names, orig_len - sum(len(p) for p in out_strict))
                final_text = "".join(out_strict) + notice
                truncated_names = all_other_names or truncated_names
            return final_text, True, truncated_names, True

    if spec is not None and spec["mode"] == "rows":
        header = spec["header"]
        body_lines = spec["body_lines"]
        pm_idx_set = set(spec["pm_indices"])
        pm_lines = [body_lines[i] for i in spec["pm_indices"]]
        pm_text = "".join(pm_lines)
        other_lines = [ln for idx, ln in enumerate(body_lines) if idx not in pm_idx_set]
        n_diff = len(pm_lines)

        def _rows_notice(omitted_rows: int, omitted_chars: int) -> str:
            return (
                f"\n...[附件 {path} 已按 max_prompt_chars 截断：差异明细段（POSSIBLE_MISMATCH，共 {n_diff} 条）已完整保留；"
                f"被截断部分：其余非差异明细行（省略 {max(0, omitted_rows)} 行 / {max(0, omitted_chars)} 字符）]...\n"
            )

        probe_notice = _rows_notice(len(other_lines), orig_len)
        eff_header = header
        if len(eff_header) + len(pm_text) + len(probe_notice) > quota:
            hdr_cap = max(0, quota - len(pm_text) - len(probe_notice))
            eff_header = header[:hdr_cap]

        if len(pm_text) + len(probe_notice) <= quota:
            other_budget = max(0, quota - len(eff_header) - len(pm_text) - len(probe_notice))
            kept_other: list[str] = []
            used_other = 0
            for ln in other_lines:
                if used_other + len(ln) <= other_budget:
                    kept_other.append(ln)
                    used_other += len(ln)
                else:
                    break
            omitted_rows = len(other_lines) - len(kept_other)
            kept_len = len(eff_header) + len(pm_text) + used_other
            notice = _rows_notice(omitted_rows, orig_len - kept_len)
            final_text = f"{eff_header}{pm_text}{''.join(kept_other)}{notice}"
            return final_text, True, ["其余非差异明细行"], True

    notice_template = (
        f"\n...[附件 {path} 已按 max_prompt_chars 截断：原长 {orig_len} 字符，已省略中间 {{omitted}} 字符]...\n"
    )
    probe_notice = notice_template.format(omitted=orig_len)
    if quota <= len(probe_notice) + 2:
        short_notice = f"[附件 {path} 已按 max_prompt_chars 截断：原长 {orig_len} 字符]"
        return short_notice[: max(0, quota)], True, ["全文"], False
    keep_total = max(0, quota - len(probe_notice))
    head_len = int(keep_total * 0.7)
    tail_len = max(0, keep_total - head_len)
    omitted = max(0, orig_len - head_len - tail_len)
    notice = notice_template.format(omitted=omitted)
    # Re-adjust if exact omitted digits changed notice length slightly
    if head_len + tail_len + len(notice) > quota:
        excess = head_len + tail_len + len(notice) - quota
        if tail_len >= excess:
            tail_len -= excess
        else:
            head_len = max(0, head_len - (excess - tail_len))
            tail_len = 0
        omitted = max(0, orig_len - head_len - tail_len)
        notice = notice_template.format(omitted=omitted)
    head = content[:head_len] if head_len > 0 else ""
    tail = content[-tail_len:] if tail_len > 0 else ""
    return f"{head}{notice}{tail}", True, ["中间段落"], False


async def _inject_attached_files(
    backend: Any,
    attach_files: list[str],
    *,
    raw_prompt: str,
    schema: dict[str, Any] | None,
    caps: WorkflowOrchestrationConfig,
    expected_candidate_sha: str | None = None,
    require_candidate_sha: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Read ``attach_files`` ONCE read-only from workspace, verify candidate-SHA binding on
    that exact read when ``require_candidate_sha`` / ``expected_candidate_sha`` is set,
    enforce char budget, and append XML blocks."""
    from src.dalton.workflows.modeling_probe import (
        MODEL_REPORT_BASENAMES,
        report_matches_candidate_sha,
    )

    base_composed = compose_child_prompt(raw_prompt, schema)
    schema_overhead = len(base_composed) - len(raw_prompt)
    # Reserve 2,000 chars for potential single schema validation_error retry
    # plus a small separator margin so composed prompt stays strictly <= caps.max_prompt_chars.
    available_budget = max(
        0,
        caps.max_prompt_chars - len(raw_prompt) - schema_overhead - _ATTACH_RETRY_RESERVE_CHARS,
    )

    # Single-read invariant: read each attached file ONCE and derive candidate-SHA binding,
    # SHA-256 digest, and (optionally truncated) injected body from that exact read.
    loaded: list[dict[str, Any]] = []
    for path in attach_files:
        text: str | None = None
        try:
            text = await backend.aread_text(path)
        except Exception:
            text = None
        if text is None or not text.strip():
            loaded.append(
                {
                    "path": path,
                    "exists": False,
                    "status": "missing",
                    "sha256": None,
                    "text": None,
                    "original_chars": 0,
                    "priority": 0,
                }
            )
            continue

        base_name = posixpath.basename(path).lower()
        if (require_candidate_sha or expected_candidate_sha) and base_name in MODEL_REPORT_BASENAMES:
            if not expected_candidate_sha or not report_matches_candidate_sha(
                path, text, expected_candidate_sha
            ):
                loaded.append(
                    {
                        "path": path,
                        "exists": False,
                        "status": "stale_model_sha256",
                        "sha256": None,
                        "text": None,
                        "original_chars": 0,
                        "priority": 0,
                    }
                )
                continue

        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        is_review_pack = base_name == "model-review-pack.md"
        loaded.append(
            {
                "path": path,
                "exists": True,
                "status": "ok",
                "sha256": sha,
                "text": text,
                "original_chars": len(text),
                "protected_chars": _protected_attachment_min_chars(path, text),
                "priority": 0 if is_review_pack else 1,
            }
        )

    def _wrap(entry: dict[str, Any], body: str | None) -> str:
        if not entry["exists"]:
            if entry.get("status") == "stale_model_sha256":
                return (
                    f'<attached_file path="{entry["path"]}" status="stale_model_sha256">'
                    f"[附件未绑定当前候选模型哈希，按本轮缺证据处理：{entry['path']}]"
                    "</attached_file>"
                )
            return f'<attached_file path="{entry["path"]}" status="missing">[文件未生成：{entry["path"]}]</attached_file>'
        return (
            f'<attached_file path="{entry["path"]}" sha256="{entry["sha256"]}">\n'
            f"{body or ''}\n"
            "</attached_file>"
        )

    # First check if all files fit verbatim
    verbatim_blocks = [_wrap(e, e["text"]) for e in loaded]
    full_joined = "\n\n".join(verbatim_blocks)
    if len(full_joined) + 2 <= available_budget:
        meta = [
            {
                "path": e["path"],
                "sha256": e["sha256"],
                "injected_sha256": e["sha256"],
                "exists": e["exists"],
                "status": e.get("status", "ok" if e["exists"] else "missing"),
                "truncated": False,
                "original_chars": e["original_chars"],
                "included_chars": e["original_chars"],
            }
            for e in loaded
        ]
        return f"{raw_prompt}\n\n{full_joined}", meta

    # Controlled budget allocation: keep missing notices, prioritize model-review-pack.md
    # and shorter files verbatim; truncate oversized files with 70%/30% head/tail split.
    sep_cost = 2 * max(0, len(loaded))
    wrapper_overhead = sum(len(_wrap(e, "")) for e in loaded)
    content_budget = max(0, available_budget - sep_cost - wrapper_overhead)

    existing_indices = [i for i, e in enumerate(loaded) if e["exists"]]
    # Priority order: model-review-pack.md first, then shorter files first
    ordered_indices = sorted(
        existing_indices,
        key=lambda i: (loaded[i]["priority"], loaded[i]["original_chars"], i),
    )

    allocations: dict[int, int] = {}
    remaining_budget = content_budget
    # First pass: model-review-pack.md keeps full content if it fits within budget
    # while leaving room for other files' protected diff-detail blocks + minimal slice.
    unresolved: list[int] = []
    for idx in ordered_indices:
        orig_len = loaded[idx]["original_chars"]
        if loaded[idx]["priority"] == 0:
            other_floor = sum(
                max(400, loaded[j].get("protected_chars", 0))
                for j in ordered_indices
                if j != idx and j not in allocations
            )
            pack_cap = max(0, remaining_budget - other_floor)
            if orig_len <= pack_cap:
                allocations[idx] = orig_len
                remaining_budget -= orig_len
                continue
        unresolved.append(idx)

    # Second pass: reserve floors for files carrying protected diff-detail sections
    # (e.g., POSSIBLE_MISMATCH entries in model-audit.md) so diff details are injected in full.
    floors: dict[int, int] = {}
    for idx in unresolved:
        pmin = min(loaded[idx]["original_chars"], int(loaded[idx].get("protected_chars", 0)))
        if pmin > 0:
            grant = min(pmin, remaining_budget)
            floors[idx] = grant
            remaining_budget -= grant
        else:
            floors[idx] = 0

    # Third pass: water-filling extra budget across unresolved files (shorter remaining need first)
    unresolved.sort(key=lambda i: (loaded[i]["original_chars"] - floors[i], i))
    for pos, idx in enumerate(unresolved):
        left = len(unresolved) - pos
        fair_extra = remaining_budget // max(1, left)
        need_extra = max(0, loaded[idx]["original_chars"] - floors[idx])
        if need_extra <= fair_extra:
            allocations[idx] = floors[idx] + need_extra
            remaining_budget -= need_extra
        else:
            allocations[idx] = floors[idx] + fair_extra
            remaining_budget -= fair_extra

    rendered_blocks: list[str] = []
    meta_out: list[dict[str, Any]] = []
    for i, entry in enumerate(loaded):
        if not entry["exists"]:
            rendered_blocks.append(_wrap(entry, None))
            meta_out.append(
                {
                    "path": entry["path"],
                    "sha256": None,
                    "injected_sha256": None,
                    "exists": False,
                    "status": entry.get("status", "missing"),
                    "truncated": False,
                    "original_chars": 0,
                    "included_chars": 0,
                }
            )
            continue
        quota = allocations.get(i, 0)
        body_text, was_truncated, truncated_sections, diff_preserved = _truncate_attachment_body(
            entry["path"], entry["text"], quota
        )
        rendered_blocks.append(_wrap(entry, body_text))
        meta_item: dict[str, Any] = {
            "path": entry["path"],
            "sha256": entry["sha256"],
            "injected_sha256": hashlib.sha256(body_text.encode("utf-8")).hexdigest(),
            "exists": True,
            "status": "ok",
            "truncated": was_truncated,
            "original_chars": entry["original_chars"],
            "included_chars": len(body_text),
        }
        if truncated_sections:
            meta_item["truncated_sections"] = truncated_sections
        if entry.get("protected_chars", 0) > 0:
            meta_item["diff_details_preserved"] = diff_preserved
        meta_out.append(meta_item)

    joined_blocks = "\n\n".join(rendered_blocks)
    return f"{raw_prompt}\n\n{joined_blocks}", meta_out


def _stop_targets_this_run() -> bool:
    """Whether the cancellation being handled is aimed at the run itself.

    A child's task is awaited through a shield, so a stop aimed at that child
    alone surfaces as ``CancelledError`` without this coroutine ever being
    cancelled — which is what separates the two cases.
    """
    current = asyncio.current_task()
    return current is not None and bool(current.cancelling())


def _child_status(task: BackgroundTask | None) -> WorkflowChildStatus:
    """The child's outcome as the run card spells it.

    The task is the single authority; only the name differs — the child
    vocabulary says ``ok`` where a task says ``completed``. A task that never
    reached a terminal status failed on the way there, and so does any status
    the vocabulary doesn't declare: widening ``TerminalStatus`` must not widen
    the wire without someone deciding it should.
    """
    status = task.terminal_status if task is not None else None
    if status == "completed":
        return "ok"
    return status if status in WORKFLOW_CHILD_STATUSES else "error"


class WorkflowDriver:
    """Run one workflow and implement its server-side host operations."""

    def __init__(self, spec: WorkflowRunSpec) -> None:
        self.spec = spec
        self.wf_task_id = spec.run_task.task_id
        self.base_rel = run_dir(spec.short_thread_id, self.wf_task_id)
        self._emitter = WorkflowEmitter(
            run_task=spec.run_task,
            registry=spec.registry,
            checkpointer=spec.checkpointer,
            thread_id=spec.thread_id,
            max_summary_bytes=spec.caps.max_summary_bytes,
        )
        self._sem: asyncio.Semaphore | None = None
        self._dispatched = 0
        self._child_seq = 0
        self._tokens_spent = 0
        # Per-child usage already folded into the total, keyed by child task id.
        self._accrued: dict[str, int] = {}
        self._started_at: float | None = None
        # Children that have announced themselves but not yet reported a
        # terminal frame, keyed by seq. A stop unwinds their coroutines only
        # after this run's own terminal frame is persisted, so the cancel path
        # reports them from here instead of waiting on them.
        self._inflight: dict[int, dict[str, Any]] = {}
        # Set once the run starts tearing down, so a child unwinding afterwards
        # is read as part of that teardown rather than as a child-alone stop.
        self._stopping = False
        # DALTON-HOOK(workflow-journal): this run's dispatch journal, resume
        # replay index and progress marker. All truth lives in workspace
        # files (see src/dalton/workflows/journal.py) — the driver holds only
        # this execution-context handle.
        self._journal = WorkflowJournal(
            spec.backend,
            base_rel=self.base_rel,
            run_id=self.wf_task_id,
            workflow=spec.meta.name,
            journal_source=spec.journal_source,
            # DALTON-HOOK(modeling-lock): isolate non-modeled earnings-deep-update
            # progress files from concurrent modeled runs.
            progress_path=resolve_workflow_progress_path(
                spec.meta.name, spec.script_args, spec.progress_path
            ),
        )
        # DALTON-HOOK(modeling-lock): track lock ownership, lease heartbeat,
        # lease-loss abort state, cancelled writer tasks, and avoid clobbering
        # holder progress on refusal.
        self._modeling_lock_held = bool(spec.modeling_lock_held)
        self._modeling_lock_heartbeat: ModelingLockHeartbeat | None = None
        self._modeling_lock_lost_error: str | None = None
        self._script_task: asyncio.Task[Any] | None = None
        self._cancelled_child_tasks: list[BackgroundTask] = []
        self._children_cancelled = False
        self._skip_progress_on_finalize = False
        # DALTON-HOOK(modeling-error-class): remember the most recent child error
        # by label so workflow scripts can classify real failure causes accurately.
        self._last_child_error_by_label: dict[str, dict[str, Any]] = {}
        # DALTON-HOOK(subagent-cross-family-reviewer): bind the actual model that
        # wrote each verified candidate workbook SHA (including timed-out writers
        # adopted after disk probe) and track the latest independent model review.
        self._modeling_writer_by_sha: dict[str, str] = {}
        self._modeling_writer_unknown_shas: set[str] = set()
        self._last_writer_dispatch: dict[str, Any] | None = None
        self._last_modeling_writer_model: str | None = None
        self._modeling_writer_model_unknown: bool = False
        self._latest_model_reviewer_meta: dict[str, Any] | None = None
        self._latest_review_attached_files: list[dict[str, Any]] = []
        # DALTON-HOOK(workflow-run-summary): compact per-step metrics written
        # on terminal state to .agents/workflow-runs/<thread>/<run_id>.json.
        self._step_summaries: list[dict[str, Any]] = []

    @staticmethod
    def _is_modeling_writer_dispatch(
        subagent_type: str,
        label: str,
        result: Any,
    ) -> bool:
        if subagent_type != "general-purpose":
            return False
        is_writer_label = (
            label in ("建模与扩列", "建模与一致预期对照", "模型构建与落盘", "一致预期对照", "模型联动修订")
            or label.startswith("模型修改 ")
        )
        is_writer_result = isinstance(result, dict) and bool(
            result.get("candidate_path")
            or (result.get("changed") is True and result.get("model_path"))
        )
        return is_writer_label or is_writer_result

    def _writer_model_for_candidate_sha(
        self,
        candidate_sha: str | None,
    ) -> tuple[str | None, bool]:
        """Return ``(writer_model, is_unknown)`` strictly bound to ``candidate_sha``."""
        sha_clean = str(candidate_sha or "").strip().lower()
        if len(sha_clean) == 64:
            if sha_clean in self._modeling_writer_by_sha:
                return self._modeling_writer_by_sha[sha_clean], False
            # Missing writer evidence for THIS verified SHA -> preserve unknown (never inherit older SHA!)
            return None, True
        if self._modeling_writer_model_unknown:
            return None, True
        return self._last_modeling_writer_model, False

    def _resolve_modeling_enabled_stages(self) -> list[str]:
        # DALTON-HOOK(dalton-tools): enable P1 modeling stages strictly based on
        # server-mounted `check_model_numbers` tool and compiled `dalton-model-reviewer`.
        stages = ["check", "consensus"]
        subagent_tools = getattr(self.spec.dispatcher, "subagent_tools", None)
        if isinstance(subagent_tools, dict):
            gp_tools = subagent_tools.get("general-purpose") or ()
            if "check_model_numbers" in gp_tools:
                stages.append("audit")
        subagent_types = getattr(self.spec.dispatcher, "subagent_types", None) or ()
        if "dalton-model-reviewer" in subagent_types:
            stages.append("review")
        return stages

    @staticmethod
    def _final_child_model(task: BackgroundTask | None) -> dict[str, Any] | None:
        # DALTON-HOOK(subagent-actual-model): shared confirmed final model reader
        # for both normal child_done and cancelled child_done. Returns None when no
        # model call ever completed on this child (never falls back to runs_on).
        if task is None:
            return None
        raw_model = getattr(task, "actual_model", None)
        raw_key = getattr(task, "actual_model_key", None)
        key = raw_key.strip() if isinstance(raw_key, str) and raw_key.strip() else None
        if key is None and isinstance(raw_model, dict) and isinstance(raw_model.get("id"), str):
            key = raw_model["id"].strip() or None
        if key is None:
            return None
        provider: str | None = None
        effort: str | None = None
        display_name: str | None = None
        if isinstance(raw_model, dict) and str(raw_model.get("id") or "").strip() == key:
            if isinstance(raw_model.get("provider"), str) and raw_model["provider"].strip():
                provider = raw_model["provider"].strip()
            if isinstance(raw_model.get("effort"), str) and raw_model["effort"].strip():
                effort = raw_model["effort"].strip()
            if isinstance(raw_model.get("display_name"), str) and raw_model["display_name"].strip():
                display_name = raw_model["display_name"].strip()
        if provider is None or display_name is None:
            try:
                from src.llms.llm import LLM

                entry = LLM.get_model_config().get_model_config(key) or {}
                if provider is None and isinstance(entry.get("provider"), str) and entry["provider"].strip():
                    provider = entry["provider"].strip()
                if display_name is None and isinstance(entry.get("display_name"), str) and entry["display_name"].strip():
                    display_name = entry["display_name"].strip()
            except Exception:
                pass
        result: dict[str, Any] = {"id": key}
        if provider:
            result["provider"] = provider
        if effort:
            result["effort"] = effort
        if display_name:
            result["display_name"] = display_name
        return result

    def _actual_child_model(self, subagent_type: str, task: BackgroundTask | None) -> str | None:
        # DALTON-HOOK(subagent-actual-model): prefer the last model that actually
        # answered a step inside the child (captures mid-run resilience fallback).
        if task is not None:
            executed = getattr(task, "actual_model_key", None)
            if isinstance(executed, str) and executed.strip():
                return executed.strip()
        # DALTON-HOOK(subagent-cross-family-reviewer): read the actual executed model
        # (including any pre-dispatch/runtime fallback or override) for a child task.
        runs_on = getattr(task, "runs_on", None) if task is not None else None
        if runs_on is not None:
            if isinstance(runs_on, dict):
                rn = str(runs_on.get("name") or runs_on.get("id") or "").strip()
                if rn:
                    return rn
            else:
                rn = str(getattr(runs_on, "name", "") or "").strip()
                if rn:
                    return rn
        mw = getattr(self.spec.dispatcher, "middleware", None)
        name_for = getattr(mw, "model_name_for", None) if mw is not None else None
        if callable(name_for):
            nm = str(name_for(subagent_type) or "").strip()
            if nm:
                return nm
        return None

    @staticmethod
    def _compute_reviewer_meta(
        modeling_model: str | None,
        reviewer_model: str | None,
    ) -> dict[str, Any] | None:
        m_mod = str(modeling_model or "").strip()
        r_mod = str(reviewer_model or "").strip()
        if not m_mod and not r_mod:
            return None
        from src.dalton.llm.role_policy import family_of

        mod_fam = family_of(m_mod) if m_mod else "unknown"
        rev_fam = family_of(r_mod) if r_mod else "unknown"
        is_cross = (
            bool(m_mod and r_mod)
            and mod_fam != "unknown"
            and rev_fam != "unknown"
            and mod_fam != rev_fam
        )
        return {
            "modeling_model": m_mod or None,
            "modeling_family": mod_fam,
            "reviewer_model": r_mod or None,
            "reviewer_family": rev_fam,
            "review_mode": "cross_family" if is_cross else "same_family_fallback",
            "review_note": (
                None
                if is_cross
                else f"未能异族审查（建模模型 {m_mod or '未知'} 与审查模型 {r_mod or '未知'} 同家族或未能判定异族）"
            ),
        }

    def _resolve_model_reviewer_meta(self) -> dict[str, Any] | None:
        # DALTON-HOOK(subagent-cross-family-reviewer): inspect live modeling vs
        # dalton-model-reviewer models so the workflow ledger records accurate
        # review_mode ("cross_family" vs "same_family_fallback" with "未能异族审查").
        if self._latest_model_reviewer_meta is not None:
            return dict(self._latest_model_reviewer_meta)
        try:
            mw = getattr(self.spec.dispatcher, "middleware", None)
            if mw is None:
                return None
            name_for = getattr(mw, "model_name_for", None)
            if not callable(name_for):
                return None
            modeling_model = (
                None
                if self._modeling_writer_model_unknown
                else (
                    self._last_modeling_writer_model
                    or str(name_for("general-purpose") or "").strip()
                )
            )
            reviewer_model = str(name_for("dalton-model-reviewer") or "").strip()
            return self._compute_reviewer_meta(modeling_model, reviewer_model)
        except Exception:
            return None

    async def _pick_dynamic_model_reviewer(
        self,
        actual_modeling_model: str,
    ) -> Any:
        # DALTON-HOOK(subagent-cross-family-reviewer): when the modeling writer
        # child actually ran on a different model than configured (e.g. after a
        # quota fallback into the default reviewer's family), pick a verified
        # available cross-family (or same-family other) TaskModel at dispatch time.
        try:
            mw = getattr(self.spec.dispatcher, "middleware", None)
            if mw is None:
                return None
            task_models = getattr(mw, "task_models", None)
            if task_models is None or not callable(getattr(task_models, "resolve", None)):
                return None
            from ptc_agent.agent.middleware.model_resilience import check_oauth_quota_cooldown
            from ptc_agent.config.agent import TaskAsk, TaskModelRefused
            from src.server.services.llm.subagents import (
                select_verified_model_reviewer_candidate,
            )

            raw_user = (self.spec.base_configurable or {}).get("user_id")
            user_id = str(raw_user).strip() or None if raw_user is not None else None
            model_pref = getattr(task_models, "_model_pref", None) or {}
            policy = getattr(task_models, "_policy", None)

            async def _verify_cand(cand_name: str) -> Any:
                resolved = await task_models.resolve(
                    TaskAsk(model=cand_name), "dalton-model-reviewer"
                )
                if resolved is None or isinstance(resolved, TaskModelRefused):
                    return None
                if getattr(resolved, "client", None) is not None:
                    cd = await check_oauth_quota_cooldown(
                        resolved.client, model_name=resolved.name, user_id=user_id
                    )
                    if cd:
                        return None
                return resolved

            _chosen, verified_tm, _meta = await select_verified_model_reviewer_candidate(
                actual_modeling_model,
                user_id=user_id,
                model_pref=model_pref if isinstance(model_pref, dict) else {},
                policy=policy,
                verify_candidate=_verify_cand,
            )
            if verified_tm is not None and not isinstance(verified_tm, bool):
                return verified_tm
            return None
        except Exception as exc:
            logger.debug(
                "[workflow] dynamic model reviewer selection skipped",
                modeling_model=actual_modeling_model,
                error=str(exc),
            )
            return None

    def _start_modeling_lock_heartbeat(self) -> None:
        # DALTON-HOOK(modeling-lock): renew the short modeling lock lease while running.
        if not self._modeling_lock_held or self._modeling_lock_heartbeat is not None:
            return
        self._modeling_lock_heartbeat = ModelingLockHeartbeat(
            self.spec.backend,
            registry=self.spec.registry,
            run_id=self.wf_task_id,
            workflow=self.spec.meta.name,
            workspace_id=(self.spec.base_configurable or {}).get("workspace_id"),
            ttl_seconds=modeling_lock_ttl(self.spec.caps),
            on_lease_lost=self._on_modeling_lock_lost,
        )
        self._modeling_lock_heartbeat.start()

    async def _on_modeling_lock_lost(self, reason: str) -> None:
        # DALTON-HOOK(modeling-lock): heartbeat renewal failed — stop admitting
        # new dispatches, cancel in-flight writer tasks, and abort the script.
        if self._modeling_lock_lost_error is not None:
            return
        self._modeling_lock_lost_error = reason
        self._stopping = True
        logger.warning(
            "Modeling lock renewal failed; cancelling in-flight children and stopping run",
            wf_task_id=self.wf_task_id,
            reason=reason,
        )
        await self._cancel_children(reason=reason)
        script_task = self._script_task
        if script_task is not None and not script_task.done():
            script_task.cancel()

    async def _stop_modeling_lock_heartbeat(self) -> None:
        # DALTON-HOOK(modeling-lock): stop lease renewal before exit or release.
        hb = self._modeling_lock_heartbeat
        self._modeling_lock_heartbeat = None
        if hb is not None:
            await hb.stop()

    async def _release_modeling_lock(self) -> None:
        # DALTON-HOOK(modeling-lock): idempotent release of this run's lock
        # after stopping heartbeat and confirming modeling writer exit.
        await self._stop_modeling_lock_heartbeat()
        if not self._modeling_lock_held:
            return
        self._modeling_lock_held = False
        writers_exited = await confirm_modeling_writers_exited(
            registry=self.spec.registry,
            owner_task_id=self.wf_task_id,
            run_id=self.wf_task_id,
            extra_tasks=list(self._cancelled_child_tasks),
            backend=self.spec.backend,
            check_sandbox_processes=self._children_cancelled,
        )
        if not writers_exited:
            logger.warning(
                "Modeling writer exit unconfirmed; keeping short-lease lock until expiry",
                wf_task_id=self.wf_task_id,
            )
            return
        await release_modeling_lock(
            self.spec.backend,
            registry=self.spec.registry,
            run_id=self.wf_task_id,
            workflow=self.spec.meta.name,
            workspace_id=(self.spec.base_configurable or {}).get("workspace_id"),
        )

    async def run(self, _request: Any = None) -> str:
        """Drive the run to a terminal state.

        Returns the summary string the launching turn shows on success;
        raises ``WorkflowRunError`` on failure/timeout (the writer wrapper
        turns that into the task's error result and ledger status).
        """
        caps = self.spec.caps
        if self.spec.project is not None:
            set_project(self.spec.project)
        self._emitter.bind_loop(asyncio.get_running_loop())
        self._sem = asyncio.Semaphore(caps.max_concurrent_children)
        self._started_at = time.time()
        self.spec.run_task.stop_at = self._started_at + caps.run_timeout
        try:
            try:
                await self._emitter.emit(
                    "run_started",
                    name=self.spec.meta.name,
                    description=self.spec.meta.description,
                    source=self.spec.source,
                )
                # DALTON-HOOK(modeling-lock): enforce per-workspace modeling
                # exclusivity even when WorkflowDriver is invoked directly
                # outside RunWorkflow; on contention do not enter modeling.
                lock_busy_error: str | None = None
                if not self._modeling_lock_held and needs_modeling_lock(
                    self.spec.meta.name, self.spec.script_args
                ):
                    try:
                        await acquire_modeling_lock(
                            self.spec.backend,
                            registry=self.spec.registry,
                            run_id=self.wf_task_id,
                            workflow=self.spec.meta.name,
                            thread_id=self.spec.thread_id,
                            workspace_id=(self.spec.base_configurable or {}).get(
                                "workspace_id"
                            ),
                            ttl_seconds=modeling_lock_ttl(caps),
                        )
                        self._modeling_lock_held = True
                    except ModelingLockBusy as lock_err:
                        self._skip_progress_on_finalize = True
                        lock_busy_error = str(lock_err)

                if lock_busy_error is not None:
                    terminal = _Terminal(error=lock_busy_error, error_code="lock_busy")
                else:
                    # DALTON-HOOK(modeling-lock): start lease heartbeat, bind
                    # server run identity and workspace root, and run the script inside a task that
                    # heartbeat lease-loss can cancel immediately.
                    self._start_modeling_lock_heartbeat()
                    ws_root = getattr(self.spec.backend, "workspace_dir", None)
                    # DALTON-HOOK(subagent-cross-family-reviewer): derive live
                    # modeling vs model-reviewer model metadata and enabled P1 stages.
                    reviewer_meta = self._resolve_model_reviewer_meta()
                    modeling_enabled_stages = self._resolve_modeling_enabled_stages()
                    script_args = bind_script_run_context(
                        self.spec.script_args,
                        run_id=self.wf_task_id,
                        run_dir=self.base_rel,
                        resumed_from=self.spec.journal_source,
                        workspace_root=(
                            ws_root.strip()
                            if isinstance(ws_root, str) and ws_root.strip()
                            else None
                        ),
                        model_reviewer_meta=reviewer_meta,
                        modeling_enabled_stages=modeling_enabled_stages,
                    )
                    script_task = asyncio.create_task(
                        run_workflow_script(
                            self.spec.script,
                            script_args,
                            host=self,
                            limits=WorkflowLimits(
                                memory_limit_mb=caps.memory_limit_mb,
                                cpu_budget_s=caps.cpu_budget_s,
                            ),
                        ),
                        name=f"workflow_script_{self.wf_task_id}",
                    )
                    self._script_task = script_task
                    outcome: WorkflowOutcome | None = None
                    try:
                        async with asyncio.timeout(caps.run_timeout):
                            outcome = await script_task
                    except asyncio.CancelledError:
                        if (
                            self._modeling_lock_lost_error is not None
                            and not _stop_targets_this_run()
                        ):
                            outcome = None
                        else:
                            raise
                    finally:
                        self._script_task = None
                        if not script_task.done():
                            script_task.cancel()
                            try:
                                await script_task
                            except BaseException:
                                pass
                    if self._modeling_lock_lost_error is not None:
                        terminal = _Terminal(
                            error=self._modeling_lock_lost_error,
                            error_code="lock_lost",
                        )
                    else:
                        assert outcome is not None
                        # Terminal bookkeeping runs outside the deadline — a run that
                        # beat the timeout must not have its finalize killed by it.
                        terminal = await self._finish_outcome(outcome)
            except asyncio.CancelledError as cancel:
                # A stop for running past its time limit ends the run as its own
                # clock would, unless a user's stop reached the run too: it
                # stamps the run cancelled, and wins.
                user_stop = self.spec.run_task.terminal_status == "cancelled"
                if user_stop or not is_time_limit_cancel(cancel):
                    await self._shielded(self._on_cancelled())
                    raise
                asyncio.current_task().uncancel()
                error = await self._shielded(
                    self._fail(
                        f"Run timed out after {caps.run_timeout}s",
                        error_code="timeout",
                    )
                )
                raise WorkflowRunError(error) from None
            except TimeoutError:
                terminal = _Terminal(
                    error=f"Run timed out after {caps.run_timeout}s",
                    error_code="timeout",
                )
            except Exception as error:
                logger.error(
                    "Workflow driver crashed",
                    wf_task_id=self.wf_task_id,
                    error=str(error),
                    exc_info=True,
                )
                terminal = _Terminal(error=str(error), error_code="driver_error")

            if terminal.error is None:
                await self._finalize("completed", result_preview=terminal.result_preview)
                return terminal.summary
            raise WorkflowRunError(
                await self._fail(terminal.error, error_code=terminal.error_code)
            )
        finally:
            # DALTON-HOOK(modeling-lock): safety net heartbeat stop & release if
            # an exception escaped before _finalize ran.
            if self._modeling_lock_held or self._modeling_lock_heartbeat is not None:
                await self._shielded(self._release_modeling_lock())

    async def _shielded(self, cleanup: Coroutine[Any, Any, Any]) -> Any:
        """Run a stop's terminal bookkeeping past a cancel of the run, so the
        run card gets its terminal frame. It checkpoints, so it counts among
        the run's writers until it ends, and like any of them it gets the tail
        drain's bounded unwind before the time-limit backstop stops it."""
        work = asyncio.ensure_future(cleanup)
        self.spec.run_task.keep_straggler(work)
        return await asyncio.shield(work)

    async def _fail(
        self, raw_error: str, *, error_code: str | None = None
    ) -> str:
        # Scrubbed and clipped once, here, because every delivery below shares
        # this string: the ledger row, the task result TaskOutput reads back,
        # and the reason the children are told. Terminal bookkeeping reaches
        # this branch as a raw exception — a checkpointer or database failure
        # carries whatever the driver happened to be holding — and unlike the
        # child record and the lifecycle frame, neither delivery scrubs it.
        # Sanitize before clipping: clipping first can split a credential and
        # leave a fragment no pattern matches.
        error = truncate_to_bytes(
            sanitize_error_text(raw_error), _RECORD_ERROR_BYTES
        )[0]
        await self._cancel_children(reason=error)
        await self._finalize("failed", error=error, error_code=error_code)
        return error

    async def _finish_outcome(self, outcome: WorkflowOutcome) -> _Terminal:
        if outcome.status != "completed":
            await self._write_json(
                "error.json",
                {
                    "status": outcome.status,
                    "error": outcome.error,
                    "error_stack": outcome.error_stack,
                },
            )
            # The failure mode rides the message the run card shows: a CPU
            # timeout and a script error are different problems, and "failed"
            # alone cannot tell the agent which one it hit.
            outcome_error_code = (
                "timeout"
                if outcome.status == "cpu_timeout"
                else (
                    "out_of_memory"
                    if outcome.status == "out_of_memory"
                    else "script_error"
                )
            )
            return _Terminal(
                error=f"Workflow {outcome.status}: {outcome.error}",
                error_code=outcome_error_code,
            )

        result_json = json.dumps(outcome.result, ensure_ascii=False, default=str)
        wrote_full = await self._write_json("result.json", outcome.result)
        display_result, truncated = truncate_to_bytes(
            result_json, self.spec.caps.max_summary_bytes
        )
        if truncated and not wrote_full:
            # The clipped copy is all that is left and the file holding the
            # rest never landed. Reporting success here would hand the agent a
            # result_ref to nothing and silently drop the omitted portion, so
            # the run fails with the reason instead.
            return _Terminal(
                error=(
                    f"Result is {len(result_json)} bytes and was truncated for "
                    f"display, but {self.base_rel}/result.json could not be "
                    f"written — the full result would be unrecoverable"
                ),
                error_code="driver_error",
            )
        # Named only where it is load bearing, and only because it is known to
        # exist: past the guard above, a truncated display always has its full
        # copy on disk, so this never points the agent at a missing file.
        remainder = (
            f"Result truncated for display — the full value is "
            f"{self.base_rel}/result.json\n"
            if truncated
            else ""
        )
        summary = (
            f"Workflow '{self.spec.meta.name}' completed: "
            f"{self._dispatched} subagent dispatch(es).\n"
            f"Result:\n{display_result}\n"
            f"{remainder}\n"
            f"Run files: {self.base_rel}/ "
            f"(per-child records under children/)"
        )
        await self._archive_result(summary, truncated=truncated, has_full=wrote_full)
        return _Terminal(
            summary=summary,
            result_preview=self._emitter.clip_result_preview(result_json),
        )

    async def _archive_result(
        self, text: str, *, truncated: bool, has_full: bool
    ) -> None:
        """Persist the run's TaskOutput text before anything reports success.

        Not best-effort, and ahead of the ``run_completed`` emit rather than
        merely the ledger CAS: a run that announced completion and then failed
        this write would leave the card settled on a status the ledger never
        adopted. Raising here routes the run down the failure arm instead,
        which is what keeps "completed" and "result readable" the same claim.
        """
        task_run_id = self.spec.run_task.task_run_id
        if not task_run_id:
            # No ledger row, so no ledger-authoritative read to satisfy —
            # TaskOutput answers such runs from the registry entry itself.
            return
        if self.spec.checkpointer is None:
            raise WorkflowRunError(
                "run result cannot be archived: the run is ledgered but has "
                "no checkpointer"
            )
        await persist_task_result(
            self.spec.checkpointer,
            self.spec.thread_id,
            self.wf_task_id,
            task_run_id=task_run_id,
            text=text,
            truncated=truncated,
            # Only advertise the file when it landed — a ref to a missing path
            # reads as "the rest is over there" and sends the agent nowhere.
            result_ref=f"{self.base_rel}/result.json" if has_full else None,
        )

    def phase(self, title: str) -> None:
        self._emitter.phase(title)
        # DALTON-HOOK(workflow-journal): remembered in memory here (``phase``
        # runs on the QuickJS worker thread) and persisted by the journal at
        # the next async boundary.
        self._journal.note_phase(str(title))

    def log(self, message: str) -> None:
        self._emitter.log(message)

    @property
    def allow_modeling_host_calls(self) -> bool:
        # DALTON-HOOK(modeling-probe): restrict modeling-only host bindings to
        # supported built-in Dalton modeling workflows (never plain/custom runs).
        return (
            self.spec.meta.name in MODELING_WORKFLOWS
            and self.spec.source in ("builtin", "prebuilt")
        )

    def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
        # DALTON-HOOK(modeling-error-class): return the last recorded error for ``label``.
        rec = self._last_child_error_by_label.get(str(label or ""))
        return engine_safe(dict(rec)) if isinstance(rec, dict) else None

    async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
        # DALTON-HOOK(modeling-probe): deterministic host-side candidate disk
        # verification (reads publish receipt + SHA-256 + readability directly
        # against the workspace backend without dispatching an LLM subagent).
        if not self.allow_modeling_host_calls:
            raise WorkflowHostError(
                "probe_model_candidate is only available to supported Dalton modeling workflows"
            )
        if self._modeling_lock_lost_error is not None:
            raise WorkflowHostError(self._modeling_lock_lost_error)
        from src.dalton.workflows.modeling_probe import probe_model_candidate

        raw_spec = dict(spec or {})
        if raw_spec.get("action") == "update_p1":
            # DALTON-HOOK(subagent-cross-family-reviewer): stamp the actual runtime
            # writer and reviewer models and injected attachment digests onto update_p1.
            if self._latest_model_reviewer_meta is not None:
                live_rm = self._latest_model_reviewer_meta
                raw_spec["modeling_model"] = live_rm.get("modeling_model")
                raw_spec["reviewer_model"] = live_rm.get("reviewer_model")
                raw_spec["review_mode"] = live_rm.get("review_mode")
                raw_spec["review_note"] = live_rm.get("review_note")
            if self._latest_review_attached_files:
                raw_spec["review_attached_files"] = list(self._latest_review_attached_files)
        if raw_spec.get("require_receipt", True) or raw_spec.get("ledger_path"):
            raw_spec["expected_run_id"] = self.wf_task_id
            raw_spec["bound_run_dir"] = self.base_rel
            raw_spec["bound_resumed_from"] = self.spec.journal_source
            if self.spec.progress_path:
                raw_spec["progress_path"] = self.spec.progress_path
        disp_lbl = str(raw_spec.get("dispatch_label") or "").strip()
        last_err = self.last_dispatch_error(disp_lbl) if disp_lbl else None
        result = await probe_model_candidate(
            self.spec.backend,
            raw_spec,
            last_dispatch_error=last_err,
        )
        # DALTON-HOOK(subagent-cross-family-reviewer): bind the verified candidate SHA
        # on disk to its actual writer model (including timed-out writers adopted after probe).
        if (
            not raw_spec.get("action")
            and isinstance(result, dict)
            and result.get("verified")
            and result.get("readable")
            and result.get("run_matched")
        ):
            probed_sha = str(result.get("model_sha256") or "").strip().lower()
            if len(probed_sha) == 64:
                if probed_sha in self._modeling_writer_by_sha:
                    self._last_modeling_writer_model = self._modeling_writer_by_sha[probed_sha]
                    self._modeling_writer_model_unknown = False
                elif probed_sha in self._modeling_writer_unknown_shas:
                    self._last_modeling_writer_model = None
                    self._modeling_writer_model_unknown = True
                elif not result.get("unchanged_prior_pair"):
                    last_w = self._last_writer_dispatch
                    last_w_model = str((last_w or {}).get("actual_model") or "").strip() or None
                    if last_w_model:
                        self._modeling_writer_by_sha[probed_sha] = last_w_model
                        self._last_modeling_writer_model = last_w_model
                        self._modeling_writer_model_unknown = False
                    else:
                        self._modeling_writer_unknown_shas.add(probed_sha)
                        self._last_modeling_writer_model = None
                        self._modeling_writer_model_unknown = True
        return engine_safe(result)

    async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
        """Dispatch one subagent for the JavaScript ``agent()`` helper."""
        # DALTON-HOOK(modeling-lock): refuse any new step once modeling lock renewal fails.
        if self._modeling_lock_lost_error is not None:
            raise WorkflowHostError(self._modeling_lock_lost_error)
        # Ahead of validation so a run at its cap says so, whatever else is
        # wrong with the call.
        if self._cap_reached():
            raise WorkflowHostError(
                "Run dispatch cap max_dispatches_per_run="
                f"{self.spec.caps.max_dispatches_per_run} has been reached"
            )
        try:
            rec = validate_dispatch(
                prompt=prompt,
                opts=opts,
                known_subagent_types=self.spec.dispatcher.subagent_types,
                default_subagent_type="general-purpose",
                caps=self.spec.caps,
            )
        except DispatchValidationError as error:
            # Misuse, not misfortune: this call fails identically on every
            # retry, so the prelude gets to treat it as a script bug. The cap
            # above and the retry-prompt cap below stay plain host errors —
            # both depend on how the run unfolded, not on the call's shape.
            raise WorkflowUsageError(str(error)) from error

        seq = self._next_seq()
        phase = rec["phase"] or self._emitter.current_phase
        label = rec["label"] or prompt[:60]
        schema = rec["schema"]

        # DALTON-HOOK(workflow-attach-files): compute review_draft candidate SHA ONCE
        # and reuse that exact 64-hex digest across attachment injection, reviewer
        # family selection, journal recording, and terminal verification.
        review_draft_path = rec.get("review_draft")
        resolved_review_draft_sha: str | None = None
        if review_draft_path:
            draft_path_s = str(review_draft_path)
            try:
                resolved_review_draft_sha = (
                    await digest_paths(self.spec.backend, [draft_path_s])
                ).get(draft_path_s)
            except Exception as error:
                logger.warning(
                    "[workflow] review draft hash failed",
                    extra={
                        "path": draft_path_s,
                        "label": label,
                        "error": str(error),
                    },
                )
                resolved_review_draft_sha = None
        rec["_resolved_review_draft_sha"] = resolved_review_draft_sha

        prompt_body = rec.get("raw_prompt", prompt)
        attached_files_meta: list[dict[str, Any]] = []
        attach_paths = rec.get("attach_files") or []
        if attach_paths:
            prompt_body, attached_files_meta = await _inject_attached_files(
                self.spec.backend,
                list(attach_paths),
                raw_prompt=prompt_body,
                schema=schema,
                caps=self.spec.caps,
                expected_candidate_sha=resolved_review_draft_sha,
                require_candidate_sha=bool(review_draft_path),
            )
            rec["prompt"] = compose_child_prompt(prompt_body, schema)
            rec["attached_files"] = attached_files_meta
            try:
                check_prompt_cap(rec["prompt"], self.spec.caps)
            except DispatchValidationError as error:
                raise WorkflowHostError(str(error)) from error

        # DALTON-HOOK(workflow-resume): a dispatch this run is resuming from
        # the previous run's journal never reaches the dispatcher — the cap
        # below counts real children only, so a replayed run keeps its budget.
        replay_entry = await self._journal.find_replayable(
            label,
            rec["prompt"],
            subagent_type=rec["subagent_type"],  # DALTON-HOOK(reviewer-contract)
            check_files=rec["check_files"],
        )
        if replay_entry is not None:
            self._last_child_error_by_label.pop(label, None)  # DALTON-HOOK(modeling-error-class)
            # DALTON-HOOK(subagent-cross-family-reviewer): bind writer model strictly
            # to verified candidate SHA and ALWAYS recompute family on replay rather
            # than restoring stale model_reviewer_meta from an earlier run.
            replayed_res = replay_entry.get("result")
            replayed_actual = str(replay_entry.get("actual_model") or "").strip() or None
            if rec["subagent_type"] == "dalton-model-reviewer":
                replayed_draft_sha = (
                    resolved_review_draft_sha
                    or str(replay_entry.get("draft_sha256") or "").strip().lower()
                    or None
                )
                eff_m, is_unk = self._writer_model_for_candidate_sha(replayed_draft_sha)
                if replayed_actual:
                    self._latest_model_reviewer_meta = self._compute_reviewer_meta(
                        None if is_unk else eff_m, replayed_actual
                    )
                else:
                    self._latest_model_reviewer_meta = {
                        "modeling_model": None if is_unk else eff_m,
                        "modeling_family": "unknown",
                        "reviewer_model": None,
                        "reviewer_family": "unknown",
                        "review_mode": "same_family_fallback",
                        "review_note": "未能异族审查（续跑日志缺少实际用模记录，保留未知状态）",
                    }
                replayed_att = replay_entry.get("attached_files")
                if isinstance(replayed_att, list) and replayed_att:
                    self._latest_review_attached_files = list(replayed_att)
                elif attached_files_meta:
                    self._latest_review_attached_files = list(attached_files_meta)
            elif replay_entry.get("is_modeling_writer") or self._is_modeling_writer_dispatch(
                rec["subagent_type"], label, replayed_res
            ):
                replayed_cand_sha = str(replay_entry.get("candidate_sha256") or "").strip().lower()
                if len(replayed_cand_sha) != 64 and isinstance(replayed_res, dict):
                    replayed_cand_sha = str(replayed_res.get("model_sha256") or "").strip().lower()
                if replayed_actual:
                    if len(replayed_cand_sha) == 64:
                        self._modeling_writer_by_sha[replayed_cand_sha] = replayed_actual
                        self._modeling_writer_unknown_shas.discard(replayed_cand_sha)
                    self._last_modeling_writer_model = replayed_actual
                    self._modeling_writer_model_unknown = False
                else:
                    if len(replayed_cand_sha) == 64:
                        self._modeling_writer_unknown_shas.add(replayed_cand_sha)
                    self._last_modeling_writer_model = None
                    self._modeling_writer_model_unknown = True

            self._emitter.log(
                f"[resume] 复用派发记录：{label}（产物哈希一致，未重新派发）"
            )
            await self._journal.record_replay(
                replay_entry, seq=seq, label=label, phase=phase
            )
            # DALTON-HOOK(workflow-run-summary): record replayed step summary.
            from src.dalton.workflows.run_summary import build_step_summary

            self._step_summaries.append(
                build_step_summary(
                    label=rec["label"],
                    step_index=len(self._step_summaries) + 1,
                    status="replayed",
                    duration_s=0.0,
                    retries=0,
                    parsed=replayed_res,
                    subagent_type=rec["subagent_type"],
                )
            )
            return engine_safe(replayed_res)

        # DALTON-HOOK(workflow-journal): the replay lookup above awaits, so
        # the admission-time cap check may be stale by the time it returns —
        # re-check and increment with no await in between, or concurrent
        # agent() calls would each admit themselves against the same count.
        if self._cap_reached():
            raise WorkflowHostError(
                "Run dispatch cap max_dispatches_per_run="
                f"{self.spec.caps.max_dispatches_per_run} has been reached"
            )
        self._dispatched += 1
        self._journal.dispatched = self._dispatched

        # DALTON-HOOK(subagent-cross-family-reviewer): when dispatching
        # dalton-model-reviewer, pick a verified-available model from a different
        # family than the ACTUAL model bound to THIS verified candidate SHA.
        initial_model_override: Any = None
        eff_modeling_for_review: str | None = None
        if rec["subagent_type"] == "dalton-model-reviewer":
            mw_for_rev = getattr(self.spec.dispatcher, "middleware", None)
            name_for_rev = getattr(mw_for_rev, "model_name_for", None) if mw_for_rev is not None else None
            bound_writer, writer_unk = self._writer_model_for_candidate_sha(
                resolved_review_draft_sha
            )
            if not writer_unk:
                eff_modeling_for_review = bound_writer or (
                    None
                    if resolved_review_draft_sha
                    else (
                        str(name_for_rev("general-purpose") or "").strip()
                        if callable(name_for_rev)
                        else ""
                    )
                ) or None
            rec["_eff_modeling_for_review"] = eff_modeling_for_review
            default_rev_name = (
                str(name_for_rev("dalton-model-reviewer") or "").strip() if callable(name_for_rev) else ""
            )
            if eff_modeling_for_review:
                from src.dalton.llm.role_policy import family_of

                m_fam = family_of(eff_modeling_for_review)
                r_fam = family_of(default_rev_name) if default_rev_name else "unknown"
                if (
                    not default_rev_name
                    or default_rev_name == eff_modeling_for_review
                    or m_fam == "unknown"
                    or r_fam == "unknown"
                    or m_fam == r_fam
                ):
                    initial_model_override = await self._pick_dynamic_model_reviewer(
                        eff_modeling_for_review
                    )

        # DALTON-HOOK(workflow-run-summary): track logical step metrics across
        # initial dispatch and any quota / schema retries.
        from src.dalton.workflows.run_summary import (
            build_step_summary,
            format_step_label,
        )

        step_index = len(self._step_summaries) + 1
        summary_label = format_step_label(rec["label"], step_index=step_index)
        step_started_at = time.time()
        step_retries = 0
        step_rec: dict[str, Any] = {
            "label": summary_label,
            "status": "running",
            "duration_s": 0.0,
            "retries": 0,
            "_started_at": step_started_at,
        }
        self._step_summaries.append(step_rec)

        def _mark_step_retrying() -> None:
            step_rec.clear()
            step_rec.update(
                {
                    "label": summary_label,
                    "status": "running",
                    "duration_s": 0.0,
                    "retries": step_retries,
                    "_started_at": step_started_at,
                }
            )

        def _sync_step_summary(completed: _ChildRun) -> None:
            elapsed = (
                completed.ended_at - step_started_at
                if completed.ended_at
                else completed.duration_s
            )
            step_rec.clear()
            step_rec.update(
                build_step_summary(
                    label=summary_label,
                    step_index=step_index,
                    status=completed.status,
                    duration_s=elapsed,
                    retries=step_retries,
                    parsed=completed.parsed,
                    subagent_type=rec["subagent_type"],
                )
            )

        active_model_override: Any = initial_model_override
        child = await self._dispatch_child(
            seq=seq,
            rec=rec,
            prompt=rec["prompt"],
            label=label,
            phase=phase,
            schema=schema,
            check_files=rec["check_files"],
            model_override=active_model_override,
            allow_quota_fallback=True,
        )
        _sync_step_summary(child)
        if child.quota_fallback_used and getattr(child.task, "runs_on", None) is not None:
            active_model_override = child.task.runs_on

        # DALTON-HOOK(subagent-quota-fallback): when a workflow child fails due
        # to subscription quota cooldown, retry ONCE on the next usable model
        # from the authorized $0 subscription pool — sharing that single switch
        # budget with pre-dispatch quota fallback (`child.quota_fallback_used`).
        if (
            child.status != "ok"
            and child.status != "invalid_schema"
            and not child.partial_artifacts
            and not child.quota_fallback_used
            and not self._cap_reached()
        ):
            retry_model = await self._pick_subscription_quota_retry_model(
                rec["subagent_type"], child
            )
            if retry_model is not None:
                self._emitter.log(
                    f"[quota-retry] 子任务「{label}」遇到订阅额度冷却，改用订阅池模型 {retry_model.name} 重试一次"
                )
                self._dispatched += 1
                self._journal.dispatched = self._dispatched
                step_retries += 1
                _mark_step_retrying()
                active_model_override = retry_model
                child = await self._dispatch_child(
                    seq=self._next_seq(),
                    rec=rec,
                    prompt=rec["prompt"],
                    label=label,
                    phase=phase,
                    schema=schema,
                    check_files=rec["check_files"],
                    model_override=active_model_override,
                    allow_quota_fallback=False,
                )
                child.quota_fallback_used = True
                _sync_step_summary(child)

        # DALTON-HOOK(subagent-cross-family-reviewer): record writer attempts even
        # on timeout/partial so subsequent disk-verified candidate adoption binds
        # the actual final writer model to its verified candidate SHA.
        def _record_child_model_binding(completed: _ChildRun) -> None:
            if rec["subagent_type"] == "dalton-model-reviewer":
                if completed.status == "ok" and not completed.partial_artifacts:
                    actual_rev = completed.actual_model
                    if eff_modeling_for_review or actual_rev:
                        self._latest_model_reviewer_meta = self._compute_reviewer_meta(
                            eff_modeling_for_review, actual_rev
                        )
                    self._latest_review_attached_files = list(completed.attached_files or attached_files_meta)
            elif self._is_modeling_writer_dispatch(rec["subagent_type"], label, completed.parsed):
                self._last_writer_dispatch = {
                    "seq": completed.seq,
                    "label": label,
                    "actual_model": completed.actual_model,
                }
                if completed.status == "ok" and not completed.partial_artifacts:
                    cand_sha_v = str(rec.get("_last_verified_cand_sha") or "").strip().lower()
                    if completed.actual_model:
                        if len(cand_sha_v) == 64:
                            self._modeling_writer_by_sha[cand_sha_v] = completed.actual_model
                            self._modeling_writer_unknown_shas.discard(cand_sha_v)
                        self._last_modeling_writer_model = completed.actual_model
                        self._modeling_writer_model_unknown = False
                    else:
                        if len(cand_sha_v) == 64:
                            self._modeling_writer_unknown_shas.add(cand_sha_v)
                        self._last_modeling_writer_model = None
                        self._modeling_writer_model_unknown = True

        _record_child_model_binding(child)

        if schema is None:
            # DALTON-HOOK(workflow-journal): `engine_safe` guards the engine
            # boundary — an empty string in a child's answer would deadlock
            # the QuickJS marshal (see its docstring), "" becomes None.
            if child.status == "ok":
                return engine_safe(child.content)
            return None
        # DALTON-HOOK(workflow-journal): a partial dispatch (declared
        # artifacts missing or empty) hands the script the same null a
        # failed child does, so no stage rides on a deliverable that is not
        # on disk.
        if child.schema_valid and not child.partial_artifacts:
            return engine_safe(child.parsed)
        if child.status != "invalid_schema" or child.partial_artifacts:
            return None

        if self._cap_reached():
            return None
        retry_prompt = compose_child_prompt(
            prompt_body, schema, validation_error=child.error
        )
        try:
            # The retry is a dispatch like any other, so it clears the same cap
            # — the first one passing says nothing about a prompt that has since
            # grown a validation error.
            check_prompt_cap(retry_prompt, self.spec.caps)
        except DispatchValidationError as error:
            raise WorkflowHostError(str(error)) from error
        self._dispatched += 1
        self._journal.dispatched = self._dispatched
        step_retries += 1
        _mark_step_retrying()
        # Grok R2 #6 fix: keep the already-selected $0 pool model (`active_model_override`)
        # on schema retry instead of reverting to the cooled-down initial model.
        retry = await self._dispatch_child(
            seq=self._next_seq(),
            rec=rec,
            prompt=retry_prompt,
            label=label,
            phase=phase,
            schema=schema,
            check_files=rec["check_files"],
            model_override=active_model_override,
            allow_quota_fallback=not child.quota_fallback_used,
        )
        _sync_step_summary(retry)
        _record_child_model_binding(retry)
        # DALTON-HOOK(workflow-journal): the retry inherits the partial gate
        # too — a redispatch whose artifacts are still missing still hands
        # the script null.
        return (
            engine_safe(retry.parsed)
            if retry.schema_valid and not retry.partial_artifacts
            else None
        )

    async def _pick_subscription_quota_retry_model(
        self,
        subagent_type: str,
        failed_child: _ChildRun,
    ) -> Any:
        # DALTON-HOOK(subagent-quota-fallback): check if failed_child hit
        # subscription quota cooldown and pick one usable $0 subscription pool
        # model to retry with.
        try:
            from src.dalton.settings import is_dalton_enabled

            if not is_dalton_enabled():
                return None
            from src.dalton.llm.subagent_quota_fallback import (
                is_quota_fallback_eligible,
                resolve_subscription_pool_fallback,
            )
            from src.dalton.workflows.modeling_probe import classify_workflow_error

            err_text = str(failed_child.error or "")
            if (
                classify_workflow_error(failed_child.status, err_text) != "quota_exhausted"
                or not is_quota_fallback_eligible(None, err_text)
            ):
                return None

            mw = getattr(self.spec.dispatcher, "middleware", None)
            if mw is None:
                return None
            raw_user = (self.spec.base_configurable or {}).get("user_id")
            user_id = str(raw_user).strip() or None if raw_user is not None else None
            runs_on = getattr(failed_child.task, "runs_on", None) if failed_child.task else None
            model_name_for = getattr(mw, "model_name_for", None)
            model_client_for = getattr(mw, "model_client_for", None)
            failed_name = (
                str(getattr(runs_on, "name", "") or "")
                or (model_name_for(subagent_type) if callable(model_name_for) else "")
            )
            failed_client = (
                getattr(runs_on, "client", None)
                or (model_client_for(subagent_type) if callable(model_client_for) else None)
            )
            excluded: list[str] = [failed_name] if failed_name else []
            default_name = model_name_for(subagent_type) if callable(model_name_for) else ""
            if default_name and default_name not in excluded:
                excluded.append(default_name)

            picked, _err = await resolve_subscription_pool_fallback(
                mw,
                subagent_type,
                failed_client=failed_client,
                failed_model_name=failed_name,
                quota_msg=err_text,
                user_id=user_id,
                excluded_models=excluded,
                unattended_turn=bool((self.spec.base_configurable or {}).get("dalton_unattended_turn")),
            )
            return picked
        except Exception as exc:
            logger.debug(
                "[workflow] subscription quota retry lookup skipped",
                subagent_type=subagent_type,
                error=str(exc),
            )
            return None

    async def _dispatch_child(
        self,
        *,
        seq: int,
        rec: dict[str, Any],
        prompt: str,
        label: str,
        phase: str | None,
        schema: dict[str, Any] | None,
        check_files: bool,
        model_override: Any = None,  # DALTON-HOOK(subagent-quota-fallback)
        allow_quota_fallback: bool = True,  # DALTON-HOOK(subagent-quota-fallback)
    ) -> _ChildRun:
        sem = self._sem
        if sem is None:
            raise RuntimeError("workflow driver has not started")
        # DALTON-HOOK(reviewer-contract): reuse the SINGLE caller-computed draft
        # SHA computed in agent() ahead of attachment injection so injection,
        # journal, ledger, and verify-done all bind to the exact same candidate SHA.
        review_draft_sha: str | None = rec.get("_resolved_review_draft_sha")
        if review_draft_sha is None and "_resolved_review_draft_sha" not in rec and rec.get("review_draft"):
            draft_path = str(rec["review_draft"])
            try:
                digests = await digest_paths(self.spec.backend, [draft_path])
                review_draft_sha = digests.get(draft_path)
            except Exception as error:
                logger.warning(
                    "[workflow] review draft hash failed",
                    extra={
                        "path": draft_path,
                        "label": label,
                        "error": str(error),
                    },
                )
        run = _ChildRun(
            seq=seq,
            label=label,
            phase=phase,
            subagent_type=rec["subagent_type"],
            started_at=time.time(),
            attached_files=list(rec.get("attached_files") or ()),  # DALTON-HOOK(workflow-attach-files)
        )
        # DALTON-HOOK(workflow-journal): the pending record lands BEFORE the
        # dispatch — a worker dying mid-child leaves an un-replayable marker
        # rather than nothing, and the rewrite below is what makes it usable.
        await self._journal.append(
            {
                "seq": seq,
                "label": label,
                "subagent_type": rec["subagent_type"],
                "phase": phase,
                "prompt_sha256": self._journal.prompt_hash(rec["prompt"]),
                # DALTON-HOOK(workflow-attach-files): persist attachment digests in journal.
                **(
                    {"attached_files": list(run.attached_files)}
                    if run.attached_files
                    else {}
                ),
                "status": "pending",
                "recorded_at": time.time(),
            }
        )

        async with sem:
            try:
                # DALTON-HOOK(modeling-lock): re-check after acquiring the concurrency
                # semaphore so a lease loss while queued never dispatches a child.
                if self._modeling_lock_lost_error is not None:
                    raise WorkflowHostError(self._modeling_lock_lost_error)
                # Children carry the LAUNCHING turn's run stamp — the same
                # stamp a Task-tool subagent of that turn would get — so the
                # standard turn collector claims, drains, and bills them.
                import inspect as _inspect

                _disp_kwargs: dict[str, Any] = {
                    "subagent_type": rec["subagent_type"],
                    "description": label,
                    "prompt": prompt,
                    "run_id": self.spec.run_task.spawned_run_id,
                    "owner_task_id": self.wf_task_id,
                    "base_configurable": self.spec.base_configurable,
                    "time_limit": self._child_time_limit(),
                }
                if self.spec.run_task.task_run_id:
                    # DALTON-HOOK(budget): link workflow child runs to this
                    # driver's task_run_id in subagent_runs.replay_facts.
                    _disp_kwargs["workflow_driver_run_id"] = self.spec.run_task.task_run_id
                try:
                    _disp_params = _inspect.signature(self.spec.dispatcher.dispatch).parameters
                    _has_varkw = any(
                        p.kind == _inspect.Parameter.VAR_KEYWORD
                        for p in _disp_params.values()
                    )
                except (TypeError, ValueError):
                    _disp_params = {}
                    _has_varkw = False
                # DALTON-HOOK(subagent-quota-fallback): enforce $0 subscription-pool-only
                # fallback and single-switch budget on workflow children.
                if model_override is not None and (_has_varkw or "model_override" in _disp_params):
                    _disp_kwargs["model_override"] = model_override
                if _has_varkw or "subscription_pool_only" in _disp_params:
                    _disp_kwargs["subscription_pool_only"] = True
                if _has_varkw or "allow_quota_fallback" in _disp_params:
                    _disp_kwargs["allow_quota_fallback"] = allow_quota_fallback

                run.task = await self.spec.dispatcher.dispatch(**_disp_kwargs)
                run.quota_fallback_used = bool(
                    getattr(run.task, "quota_fallback_used", False)
                )
                run.actual_model = self._actual_child_model(rec["subagent_type"], run.task)
                await self._emitter.emit(
                    "child_started",
                    seq=seq,
                    label=label,
                    subagent_type=rec["subagent_type"],
                    workflow_phase=phase,
                    child_task_id=run.task.task_id,
                )
                self._inflight[seq] = {
                    "task": run.task,
                    "phase": phase,
                    "started_at": run.started_at,
                }
                await self._await_child(run)
                # DALTON-HOOK(subagent-actual-model): refresh actual_model after child finishes
                # so mid-run ModelResilienceMiddleware fallback is reflected in child_done and record.
                run.actual_model = (
                    self._actual_child_model(rec["subagent_type"], run.task)
                    or run.actual_model
                )
                # Read-only accrual at child completion: the turn collector
                # later snapshots-and-clears per_call_records when it bills,
                # so this must run first (and must never clear them itself).
                run.tokens_used = self._accrue_tokens(run.task)
            except asyncio.CancelledError:
                raise
            except Exception as dispatch_error:
                run.error = str(dispatch_error)

        run.status = _child_status(run.task)
        if schema is not None and run.status == "ok" and run.content is not None:
            # Off the loop: this walks agent-supplied schema against model
            # output, and both are sized by the turn rather than by us.
            run.schema_valid, run.parsed, schema_error = await asyncio.to_thread(
                parse_schema_result, run.content, schema
            )
            if not run.schema_valid:
                run.status = "invalid_schema"
                run.error = schema_error
            else:
                # DALTON-HOOK(reviewer-contract): the reviewer contract that a
                # JSON Schema cannot express (schema_max_depth bars item
                # element constraints): items must cover checks 1..9 with a
                # usable shape. A reply that fails it is an invalid output —
                # schema_valid False, the invalid_schema status (so the same
                # retry fires and the journal outcome carries no result, which
                # is what keeps resume from ever reusing it).
                if rec["subagent_type"] == "dalton-reviewer":
                    from src.dalton.publish.review import reviewer_reply_error

                    contract_error = reviewer_reply_error(run.parsed)
                    if contract_error:
                        run.schema_valid = False
                        run.status = "invalid_schema"
                        run.error = contract_error

        # DALTON-HOOK(workflow-journal): an ok answer whose own files are
        # missing or empty is a partial dispatch, not a success — the child
        # executed and answered, but the deliverable the workflow runs for
        # is not on disk (R3a #5: knowledge-revision.json never written,
        # branch files blocked at the time limit and reported as gaps).
        # Judged before the frames and records below, so every view of the
        # child — the journal entry, the per-child record, the child_done
        # frame, the script's null — carries the verdict. ``error`` is the
        # one existing wire status that says non-success without claiming a
        # timeout or a schema problem; the error text names the files.
        # Probe dispatches (checkFiles: false) report files that may
        # legitimately not exist and are not judged.
        if run.status == "ok" and check_files:
            ok_value = engine_safe(
                run.parsed if schema is not None else run.content
            )
            missing = await missing_declared_artifacts(self.spec.backend, ok_value)
            if missing:
                run.partial_artifacts = missing
                run.error = "声明的产物缺失或为空：" + "；".join(missing)
                run.status = "error"
                logger.warning(
                    "[workflow] dispatch declared artifacts that are missing "
                    "or empty; recorded partial",
                    label=label,
                    phase=phase,
                    missing=missing,
                    thread_id=self.spec.thread_id,
                )

        run.ended_at = time.time()
        if run.content is not None:
            run.content, run.truncated = truncate_to_bytes(
                run.content, self.spec.caps.max_result_bytes
            )
        self._inflight.pop(seq, None)
        # DALTON-HOOK(subagent-actual-model): resolve confirmed final executed model once.
        run.final_model = self._final_child_model(run.task)
        await self._emitter.emit(
            "child_done",
            seq=seq,
            status=run.status,
            duration_s=run.duration_s,
            workflow_phase=phase,
            child_task_id=run.task.task_id if run.task else None,
            error=run.error,
            tokens_used=run.tokens_used,
            tokens_spent=self._tokens_spent,
            final_model=run.final_model,
        )
        await self._write_json(f"children/{seq:03d}.json", run.to_record())
        # DALTON-HOOK(modeling-error-class): record non-ok child error with
        # canonical category (quota_exhausted / timeout / other) by label.
        if run.status == "ok" and not run.partial_artifacts:
            self._last_child_error_by_label.pop(label, None)
        else:
            from src.dalton.workflows.modeling_probe import classify_workflow_error

            sanitized_err = run.to_record().get("error")
            if sanitized_err == "":
                sanitized_err = None
            self._last_child_error_by_label[label] = {
                "status": run.status or "error",
                "error": sanitized_err,
                "category": classify_workflow_error(run.status, sanitized_err),
            }
        # DALTON-HOOK(workflow-journal): the outcome record replaces the
        # pending one, keyed by the logical call's prompt (rec["prompt"]), not a
        # schema-retry prompt, so resume finds a retried success too; only an ``ok`` entry with artifact digests is ever
        # replayable, so a failed or in-flight child never comes back as work.
        # Partial is judged before ``run.status`` (which it has already set to
        # ``error`` for the frames) so the journal keeps its own word for it.
        if run.partial_artifacts:
            result_value = run.parsed if schema is not None else run.content
            await self._journal.append(
                {
                    "seq": seq,
                    "label": label,
                    "subagent_type": rec["subagent_type"],
                    "phase": phase,
                    "prompt_sha256": self._journal.prompt_hash(rec["prompt"]),
                    "status": "partial",
                    "result": engine_safe(result_value),
                    "result_kind": "parsed" if schema is not None else "text",
                    "artifacts": [],
                    # DALTON-HOOK(reviewer-contract): caller-computed binding.
                    "draft_sha256": review_draft_sha,
                    "review_draft": rec.get("review_draft"),
                    # DALTON-HOOK(workflow-attach-files): persist attachment digests in journal.
                    **(
                        {"attached_files": list(run.attached_files)}
                        if run.attached_files
                        else {}
                    ),
                    "missing_artifacts": list(run.partial_artifacts),
                    "error": run.error,
                    "replayable": False,
                    "recorded_at": time.time(),
                }
            )
        elif run.status == "ok":
            result_value = run.parsed if schema is not None else run.content
            result_value = engine_safe(result_value)
            records = await artifact_records(self.spec.backend, result_value)
            is_writer_disp = self._is_modeling_writer_dispatch(
                rec["subagent_type"], label, result_value
            )
            verified_cand_sha: str | None = None
            if is_writer_disp and isinstance(result_value, dict):
                cand_rel = str(
                    result_value.get("candidate_path") or result_value.get("model_path") or ""
                ).strip()
                if cand_rel and records:
                    for art_rec in records:
                        if isinstance(art_rec, dict) and str(art_rec.get("path") or "").strip() == cand_rel:
                            verified_cand_sha = str(art_rec.get("sha256") or "").strip() or None
                            break
                if not verified_cand_sha:
                    verified_cand_sha = str(result_value.get("model_sha256") or "").strip() or None
            rec["_last_verified_cand_sha"] = verified_cand_sha
            rev_meta_journal: dict[str, Any] | None = None
            if rec["subagent_type"] == "dalton-model-reviewer":
                eff_mod_rev = rec.get("_eff_modeling_for_review")
                if eff_mod_rev or run.actual_model:
                    rev_meta_journal = self._compute_reviewer_meta(eff_mod_rev, run.actual_model)
            await self._journal.append(
                {
                    "seq": seq,
                    "label": label,
                    "subagent_type": rec["subagent_type"],
                    "phase": phase,
                    "prompt_sha256": self._journal.prompt_hash(rec["prompt"]),
                    "status": "ok",
                    "result": result_value,
                    "result_kind": "parsed" if schema is not None else "text",
                    "artifacts": records or [],
                    # DALTON-HOOK(subagent-cross-family-reviewer): persist actual model
                    # & reviewer metadata with verified candidate hash so resume never loses them.
                    **({"actual_model": run.actual_model} if run.actual_model else {}),
                    **({"is_modeling_writer": True} if is_writer_disp else {}),
                    **({"candidate_sha256": verified_cand_sha} if verified_cand_sha else {}),
                    **({"model_reviewer_meta": rev_meta_journal} if rev_meta_journal else {}),
                    # DALTON-HOOK(reviewer-contract): caller-computed binding
                    # of a reviewer dispatch to the draft it reviewed. A
                    # reviewDraft whose hash could not be computed is never
                    # replayable — resume must re-dispatch the review against
                    # the draft that is actually there (round 3 #5).
                    "draft_sha256": review_draft_sha,
                    "review_draft": rec.get("review_draft"),
                    # DALTON-HOOK(workflow-attach-files): persist attachment digests in journal.
                    **(
                        {"attached_files": list(run.attached_files)}
                        if run.attached_files
                        else {}
                    ),
                    "replayable": records is not None
                    and not (rec.get("review_draft") and review_draft_sha is None),
                    "recorded_at": time.time(),
                }
            )
        else:
            is_writer_non_ok = self._is_modeling_writer_dispatch(
                rec["subagent_type"], label, None
            )
            await self._journal.append(
                {
                    "seq": seq,
                    "label": label,
                    "subagent_type": rec["subagent_type"],
                    "phase": phase,
                    "prompt_sha256": self._journal.prompt_hash(rec["prompt"]),
                    # DALTON-HOOK(subagent-cross-family-reviewer): record actual model
                    # even on timeout/error so timed-out writer provenance is preserved.
                    **({"actual_model": run.actual_model} if run.actual_model else {}),
                    **({"is_modeling_writer": True} if is_writer_non_ok else {}),
                    # DALTON-HOOK(workflow-attach-files): persist attachment digests in journal.
                    **(
                        {"attached_files": list(run.attached_files)}
                        if run.attached_files
                        else {}
                    ),
                    "status": run.status,
                    "error": run.to_record()["error"],
                    "recorded_at": time.time(),
                }
            )
        return run

    def _child_time_limit(self) -> float:
        """The clock a child starts on: its own cap, or what is left of the
        run's when that ends first.

        The driver kills a child at whichever comes first, so a child on the
        turn's longer clock was asked for its answer after it was gone. Read
        when it is dispatched, past the concurrency gate, since a child that
        waited there has that much less of the run left.
        """
        caps = self.spec.caps
        started = self._started_at if self._started_at is not None else time.time()
        return min(caps.child_timeout, caps.run_timeout - (time.time() - started))

    async def _await_child(self, run: _ChildRun) -> None:
        """Await one dispatched child and settle how it ended.

        Every arm leaves the task at a terminal status and ``run`` holding
        either content or an error, never both.
        """
        task = run.task
        try:
            # DALTON-HOOK(subagent-caps): child_timeout starts when the slot is
            # acquired, not while queued waiting for a slot.
            from src.dalton.subagent_slots import (
                wait_until_subagent_slot_acquired,
            )

            if await wait_until_subagent_slot_acquired(task):
                run.started_at = time.time()
                if run.seq in self._inflight:
                    self._inflight[run.seq]["started_at"] = run.started_at
            result = await asyncio.wait_for(
                asyncio.shield(task.asyncio_task),
                timeout=self.spec.caps.child_timeout,
            )
            task.adopt_writer_outcome(task.asyncio_task)
            ok, run.content = extract_result_content(result)
            if not ok:
                run.error, run.content = run.content, None
        except asyncio.TimeoutError:
            run.error = f"Timed out after {self.spec.caps.child_timeout}s"
            # Durable intent before signalling the writer (registry cancel-path
            # invariant): a worker dying mid-unwind must recover this child as
            # cancelled, not worker_lost. A timeout is this run's own verdict on
            # one child, not a scope teardown, so it settles the task directly
            # rather than through the registry's owner-scoped cancel.
            await self.spec.registry.stamp_cancel_intent([task])
            task.force_cancel(run.error, status="timeout")
            # `force_cancel` only *schedules* the cancellation, and the writer
            # merges its token tracker in its own settle `finally`. Accrual
            # runs the moment this returns and caches what it reads, so
            # without this wait a timed-out child reports zero tokens for the
            # life of the run. Bounded, and already cancelled: this waits on
            # an unwind, not on the work.
            if task.asyncio_task is not None:
                await asyncio.wait(
                    [task.asyncio_task], timeout=_CANCEL_SETTLE_TIMEOUT
                )
        except asyncio.CancelledError as cancel:
            # Either signal alone misses an ordering: the sweep sets _stopping
            # before children unwind, while a stop delivered straight to this
            # coroutine arrives before the sweep runs.
            if self._stopping or _stop_targets_this_run():
                # The run is unwinding and nothing downstream will run, so
                # report the child here, shielded. The cancel sweep usually got
                # there first, making this a no-op.
                await asyncio.shield(self._emit_child_cancelled(run.seq))
                raise
            # DALTON-HOOK(subagent-caps): a time-limit stop on the child
            # writer must settle as a timeout rather than a user cancel.
            if is_time_limit_cancel(cancel):
                run.error = "Timed out: still running past its time limit"
                task.force_cancel(run.error, status="timeout")
                return
            # Only this child was stopped; the run is live. agent() resolves to
            # null for any child that does not succeed, so fall through and
            # report this one the same way — unwinding here would strand the
            # script's promise and kill the run.
            run.error = "Cancelled"
            task.mark_cancelled()
        except Exception as child_error:
            run.error = str(child_error)
            task.mark_error(run.error)

    def _cap_reached(self) -> bool:
        """Whether the run has spent its dispatch budget.

        The counter is the driver's, so the cap is the driver's: both the
        script's ``agent()`` and the schema retry (which never reaches
        ``validate_dispatch``) admit themselves here. Every caller must
        increment with no await in between — concurrent ``agent()`` calls are
        separate tasks, and a suspension point there would let each of them
        admit itself against the same stale count.
        """
        return self._dispatched >= self.spec.caps.max_dispatches_per_run

    def _next_seq(self) -> int:
        seq = self._child_seq
        self._child_seq += 1
        return seq

    def _accrue_tokens(self, task: BackgroundTask) -> int:
        """Fold one child's usage into the run total, at most once per child.

        A child settles inside ``_await_child`` but stays in ``_inflight``
        until its own frame is emitted, so a stop landing in between makes the
        cancel path report a child the normal path also accrues. Both callers
        get the same per-child number; only the first moves the run total.
        """
        cached = self._accrued.get(task.task_id)
        if cached is not None:
            return cached
        child_total = 0
        for record in task.per_call_records or []:
            usage = record.get("usage") or {}
            total = usage.get("total_tokens")
            if total is None:
                total = (usage.get("input_tokens") or 0) + (
                    usage.get("output_tokens") or 0
                )
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                child_total += int(total)
        self._accrued[task.task_id] = child_total
        self._tokens_spent += child_total
        return child_total

    async def _emit_child_cancelled(self, seq: int) -> None:
        """Report an in-flight child as stopped, once."""
        rec = self._inflight.pop(seq, None)
        if rec is None:
            return
        task = rec["task"]
        # DALTON-HOOK(subagent-actual-model): share final executed model lookup with normal completion.
        final_model = self._final_child_model(task)
        await self._emitter.emit(
            "child_done",
            terminal=True,
            seq=seq,
            status="cancelled",
            duration_s=round(time.time() - rec["started_at"], 1),
            workflow_phase=rec["phase"],
            child_task_id=task.task_id,
            error=None,
            tokens_used=self._accrue_tokens(task),
            tokens_spent=self._tokens_spent,
            final_model=final_model,
        )

    async def _cancel_children(self, *, reason: str) -> int:
        self._stopping = True
        # DALTON-HOOK(modeling-lock): snapshot in-flight child tasks before
        # _emit_child_cancelled clears _inflight so release confirms they exited.
        if self._inflight:
            self._children_cancelled = True
            for rec in self._inflight.values():
                task = rec.get("task")
                if task is not None:
                    self._cancelled_child_tasks.append(task)
        cancelled = await self.spec.registry.cancel_owner_children(
            self.wf_task_id, reason=reason
        )
        if cancelled > 0:
            self._children_cancelled = True
        # Their own coroutines unwind after this run's terminal frame is already
        # snapshotted, so the last word on each child has to be said here.
        for seq in sorted(self._inflight):
            await self._emit_child_cancelled(seq)
        return cancelled

    async def _on_cancelled(self) -> None:
        try:
            await self._cancel_children(reason="Workflow cancelled")
            await self._finalize(
                "cancelled", error="Workflow cancelled", error_code="cancelled"
            )
        except Exception:
            logger.warning(
                "Workflow cancel cleanup failed",
                wf_task_id=self.wf_task_id,
                exc_info=True,
            )

    async def _finalize(
        self,
        status: WorkflowRunStatus,
        *,
        error: str | None = None,
        error_code: str | None = None,
        result_preview: str | None = None,
    ) -> None:
        """Emit completion and write terminal status.

        The emit goes first: on thread-cancel the registry entry may be torn
        down while the (slow) sandbox status write is in flight, and a late
        emit against a cleared registry is a silent no-op.
        """
        await self._emitter.emit(
            "run_completed",
            terminal=True,
            status=status,
            error=error,
            result_preview=result_preview,
            children_total=self._child_seq,
            tokens_spent=self._tokens_spent,
            duration_s=(
                round(time.time() - self._started_at, 1)
                if self._started_at is not None
                else None
            ),
        )
        ended_at = time.time()
        payload = {
            "run_id": self.wf_task_id,
            "status": status,
            "name": self.spec.meta.name,
            "dispatched_total": self._dispatched,
            "error": error,
            "updated_at": ended_at,
        }
        await self._write_json("status.json", payload)
        # DALTON-HOOK(workflow-run-summary): write compact terminal run summary
        # to normally-synced .agents/workflow-runs/<thread>/<run_id>.json.
        try:
            from src.dalton.workflows.run_summary import write_workflow_run_summary

            await write_workflow_run_summary(
                self.spec.backend,
                short_thread_id=self.spec.short_thread_id,
                run_id=self.wf_task_id,
                workflow_name=self.spec.meta.name,
                status=status,
                started_at=self._started_at,
                ended_at=ended_at,
                error=error,
                error_code=error_code,
                steps=self._step_summaries,
            )
        except Exception:
            logger.debug(
                "Failed to write compact workflow run summary",
                wf_task_id=self.wf_task_id,
                exc_info=True,
            )
        # DALTON-HOOK(workflow-journal): the terminal progress write is what
        # retires the marker the launching skill resumes from.
        # DALTON-HOOK(modeling-lock): skip touching shared progress when this
        # run was turned away by another active holder, and release our lock.
        if not self._skip_progress_on_finalize:
            await self._journal.write_progress(status)
        await self._release_modeling_lock()
        await self._emitter.persist_snapshot()

    async def _write_json(self, path: str, value: Any) -> bool:
        """Write one run artifact; False if it did not land.

        Most artifacts are best-effort and ignore the result — ``result.json``
        does not, because it is the only full copy of a truncated result.
        """
        full_path = f"{self.base_rel}/{path}"
        try:
            return bool(
                await self.spec.backend.awrite_text(
                    full_path,
                    json.dumps(value, ensure_ascii=False, default=str),
                )
            )
        except Exception:
            logger.debug(
                "Failed to write workflow run artifact",
                path=full_path,
                exc_info=True,
            )
            return False
