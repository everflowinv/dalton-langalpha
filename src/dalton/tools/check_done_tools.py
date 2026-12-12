"""Direct LangChain tool `dalton_check_done`: verify a workflow/skill's completion contract, read-only (workflow completion contracts).

The tool re-checks what the run claimed to produce — files, markers, sizes,
mtimes, validator scripts, knowledge versions, verdicts, the check_draft
sidecar hash and THIS run's review pass — against the contract on disk. It
never writes: fixing the gaps is the main agent's job.

Fail-closed throughout: anything that cannot be verified (a file the backend
cannot read, an mtime the sandbox will not report, a dead database query, a
glob the environment cannot run) is a ``missing`` entry saying 无法核对，
请重试 — never a warning, never a pass. Only checks whose SKILL marks the
step optional degrade to warnings, and every optional failure mode does.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import shlex
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Annotated, Any
from zoneinfo import ZoneInfo

import orjson
import structlog
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from src.dalton.knowledge.profiles import (
    PROFILE_SECTOR,
    resolve_workspace_profile,
)
from src.dalton.publish.language import (
    _REVIEWABLE_ROOTS,
    SIDECAR_SUFFIXES,
    is_reviewable_deliverable,
)
from src.dalton.publish.review import effective_review_verdict, reviewer_reply_error
from src.dalton.tools.knowledge_tools import _extract_run_identity
from src.dalton.workflows.contracts import (
    ContractError,
    load_contract,
    missing_params,
    render_command,
    render_template,
)
from src.server.database.pool import get_db_connection
from src.tools.secretary._commands import InjectedToolCallId

logger = structlog.get_logger(__name__)

# `render_audit_md` writes the draft hash as ``- **草稿哈希**：`<16 hex>…```.
_DRAFT_HASH_RE = re.compile(r"草稿哈希[^\n]*?`([0-9a-f]{8,64})")
# A review journal record's echoed draft hash is the full 64-hex digest.
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# Reviewer dispatch labels across the shipped workflows (审稿 / 独立审稿 /
# `<TICKER> 审稿` / `复审 N`).
_REVIEW_LABEL_RE = re.compile("审稿|复审")

_VALIDATOR_OUTPUT_CHARS = 300

_RUN_STATUS_GLOB = ".agents/threads/*/workflows/*/status.json"

# Freshness tolerance shared by every "written this run" judgment: absorbs
# Postgres `::bigint` rounding, 1s `stat -c %Y` granularity, and minor
# host/sandbox clock skew (a sandbox clock 2s behind must not fail its own
# just-written file).
MTIME_TOLERANCE_SECONDS = 5

# The one gap a named-but-undatable turn reports: no silent fallback window.
_RUN_START_UNAVAILABLE_MESSAGE = (
    "无法核对本轮完成情况（读不到本轮开始时间），请稍后重试 dalton_check_done。"
)


def _thread_prefix(thread_id: str | None) -> str:
    """The journal/status glob prefix narrowed to ONE thread when its id is
    known (run dirs live under the 8-char short id, `agent.py`'s spelling)."""
    if thread_id:
        return f".agents/threads/{str(thread_id)[:8]}/workflows/"
    return ".agents/threads/*/workflows/"


class _CannotVerify(Exception):
    """A check could not run — surfaces as ``missing`` with 无法核对，请重试."""


class _RunStartUnavailable(_CannotVerify):
    """The current turn is named (``conversation_run_id``) but its start could
    not be read: the check cannot be anchored to the run, and falling back to a
    calendar-day window would silently admit whatever else the workspace
    holds, so the caller reports a retryable gap instead."""


@dataclass
class _FileInfo:
    exists: bool
    size: int
    text: str | None
    mtime_epoch: int | None = None


def _today_start_utc() -> datetime:
    """The one ``since`` this tool uses: this execution's day, UTC midnight.

    The report's ``as_of``/``release_date`` anchor paths only — a "latest"
    anchor is not a date at all, and a knowledge version written yesterday
    against today's check would be a silent pass."""
    now = datetime.now(timezone.utc)
    return datetime(now.year, now.month, now.day, tzinfo=timezone.utc)


# US research anchors its freshness window in America/New_York: the covered
# markets' own clock, independent of the caller's timezone (audit #20 — a
# UTC-midnight window drops every version written before an Asia-morning
# crossing).
_US_EASTERN = ZoneInfo("America/New_York")


def _day_start_eastern(day: str) -> datetime | None:
    """Midnight of ``day`` (``YYYY-MM-DD``) in US/Eastern, or None when ``day``
    is not a parseable date. The window's day boundary is the market's, not
    UTC's and not the viewer's."""
    try:
        base = datetime.fromisoformat(f"{day}T00:00:00")
    except ValueError:
        return None
    return base.replace(tzinfo=_US_EASTERN)


async def _read_text(backend: Any, path: str) -> str | None:
    try:
        return await backend.aread_text(path)
    except Exception:
        return None


# The existence probe prints exactly one of these; an output with neither
# (an error string, or nothing) means the probe could not run.
_PROBE_PRESENT = "__DALTON_EXISTS__"
_PROBE_ABSENT = "__DALTON_ABSENT__"


async def _read_text_diagnosed(backend: Any, path: str) -> tuple[str, str | None]:
    """("ok", text) | ("missing", None) | ("error", None).

    ``missing`` demands an affirmative absence: the shell probe RAN and
    printed its ABSENT marker — nothing else qualifies. A None read proves
    nothing either way: the read layer answers None for an empty file and a
    UTF-8 decode failure just as for a missing one (``sandbox files.py``).
    No marker in the probe output — ``SandboxBackend.aexecute`` turns a dead
    sandbox into exit code 1 with an error string — leaves existence
    unknown, and unknown must never read as absent."""
    try:
        text = await backend.aread_text(path)
        if text is not None:
            return "ok", text
    except Exception:
        pass
    probe = await _run_command(
        backend,
        # Grouped so a failed `cd <workspace>` prints no marker at all
        # instead of falling into the ABSENT arm of `||`.
        f"{{ test -e {shlex.quote(path)} && echo {_PROBE_PRESENT} "
        f"|| echo {_PROBE_ABSENT}; }}",
    )
    if probe is not None:
        if _PROBE_PRESENT in probe[1]:
            return "error", None  # present but unreadable
        if _PROBE_ABSENT in probe[1]:
            return "missing", None
    # No marker (or no command runner at all): the probe never answered, so
    # existence stays unknown no matter how the read came back None.
    return "error", None


def _workspace_cd(backend: Any) -> str:
    """``cd <workspace> && `` prefix for sandbox commands.

    ``SandboxBackend.aexecute`` runs at the computer root while relative
    file paths resolve against the workspace folder — without this prefix
    every wc/stat/test/validator lands in the wrong directory and binary
    artifacts read as missing."""
    workspace_dir = getattr(backend, "workspace_dir", None)
    if workspace_dir:
        return f"cd {shlex.quote(str(workspace_dir))} && "
    return ""


async def _run_command(backend: Any, command: str) -> tuple[int, str] | None:
    """Run one command in the workspace sandbox; None when this backend
    cannot execute at all (a required check then fails closed)."""
    execute = getattr(backend, "aexecute", None)
    if execute is None:
        return None
    command = _workspace_cd(backend) + command
    try:
        response = await execute(command)
        return int(getattr(response, "exit_code", 1)), str(
            getattr(response, "output", "")
        )
    except Exception as error:
        logger.warning(
            "dalton_check_done command failed", command=command, error=str(error)
        )
        return 1, str(error)


async def _file_info(backend: Any, path: str) -> _FileInfo:
    """Existence + byte size (+ mtime) for one path. Probes prefer the
    sandbox shell because models and contracts are binary (.xlsx); a probe
    the sandbox cannot answer leaves the field unknown, and the caller fails
    closed on whatever it needed."""
    result = await _run_command(backend, f"wc -c < {shlex.quote(path)}")
    mtime: int | None = None
    stat = await _run_command(backend, f"stat -c %Y {shlex.quote(path)}")
    if stat is not None and stat[0] == 0:
        try:
            mtime = int(stat[1].strip().splitlines()[-1])
        except (ValueError, IndexError):
            mtime = None
    if result is not None and result[0] == 0:
        try:
            size = int(result[1].strip().splitlines()[-1])
            return _FileInfo(True, size, None, mtime)
        except (ValueError, IndexError):
            pass
    status, text = await _read_text_diagnosed(backend, path)
    if status != "ok" or text is None:
        return _FileInfo(False, 0, None, mtime)
    return _FileInfo(True, len(text.encode("utf-8")), text, mtime)


async def _glob(backend: Any, pattern: str) -> list[str] | None:
    glob_paths = getattr(backend, "aglob_paths", None)
    if glob_paths is None:
        return None
    try:
        return [str(p) for p in await glob_paths(pattern, ".")]
    except Exception:
        return None


def _version_of(path: str) -> int | None:
    """The trailing ``-vN`` version of a model-style path, else None."""
    match = re.search(r"-v(\d+)(?:\.[^.]+)?$", path)
    return int(match.group(1)) if match else None


def _optional(artifact: dict[str, Any]) -> bool:
    return bool(artifact.get("optional"))


async def _derived_artifact_paths(
    backend: Any, artifact: dict[str, Any], params: dict[str, Any]
) -> tuple[list[str] | None, list[str]]:
    """(paths, problems): expand a ``derive`` artifact into one concrete path
    per JSON entry. Problems are missing entries — a ticker row without its
    field is a gap, not a skip."""
    derive = artifact["derive"]
    doc_path = render_template(derive["json"], params)
    status, text = await _read_text_diagnosed(backend, doc_path)
    problems: list[str] = []
    if status == "error":
        return None, [f"清单文件读取出错，无法核对（{doc_path}），请重试。"]
    if status == "missing" or text is None:
        return None, [f"产物 {artifact['path']} 的清单文件缺失（{doc_path}），无法逐项核对。"]
    try:
        doc = json.loads(text)
    except ValueError:
        return None, [f"产物 {artifact['path']} 的清单不可解析（{doc_path}），请重试。"]
    items = doc.get(derive["pointer"]) if isinstance(doc, dict) else None
    if not isinstance(items, list):
        return None, [f"产物 {artifact['path']} 的清单缺少列表 {derive['pointer']}，请重试。"]
    field = derive["field"]
    paths: list[str] = []
    for index, item in enumerate(items):
        value = item.get(field) if isinstance(item, dict) else None
        if value is None:
            problems.append(
                f"产物 {artifact['path']}：清单第 {index + 1} 项缺少 {field}，无法核对。"
            )
            continue
        paths.append(render_template(artifact["path"], {**params, field: str(value)}))
    return paths, problems


_FILENAME_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _parse_iso_day(text: str) -> str | None:
    """Canonical ``YYYY-MM-DD`` when ``text`` is a real calendar date, else None."""
    if not _FILENAME_DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _relevant_variant_days(
    params: dict[str, Any], since_epoch: int | None
) -> set[str] | None:
    """The calendar days a variant's FILENAME may name: the run's ``as_of``
    day and the Eastern business day of the window start (the same two a
    caller legitimately spells). None when neither parses — then no variant
    can pass the date test at all."""
    days: set[str] = set()
    anchor = str(
        params.get("as_of") or params.get("release_date") or params.get("end") or ""
    ).strip()
    parsed_anchor = _parse_iso_day(anchor)
    if parsed_anchor is not None:
        days.add(parsed_anchor)
    if since_epoch is not None:
        days.add(
            datetime.fromtimestamp(since_epoch, tz=_US_EASTERN).date().isoformat()
        )
    return days or None


async def _run_written_variant(
    backend: Any,
    artifact: dict[str, Any],
    params: dict[str, Any],
    missing_path: str,
    since_epoch: int | None,
) -> tuple[str, _FileInfo] | None:
    """The file this run actually wrote where the dated template found nothing.

    A dated deliverable (``research/{as_of}-delta.md``) is conventionally named
    for the business day, but a caller crossing a midnight boundary may spell a
    different calendar day than the template rendered. ``variant_glob`` widens
    the dated segment to ``*``; a match counts only when its FILENAME names a
    day this run could legitimately spell (``as_of`` or the window start's
    Eastern business day) AND it is provably written this run (mtime at/after
    the window start) — a re-saved old note must not stand in for this run's
    deliverable. Newest qualifying match wins. None when the contract declares
    no variant, the glob cannot run, or nothing qualifies — an unreadable mtime
    or an undated filename proves nothing and reads as no match."""
    pattern = artifact.get("variant_glob")
    if not pattern or since_epoch is None:
        return None
    days = _relevant_variant_days(params, since_epoch)
    matches = await _glob(backend, render_template(pattern, params))
    if matches is None:
        return None
    best: tuple[str, _FileInfo] | None = None
    for candidate in (m for m in matches if not m.endswith(SIDECAR_SUFFIXES)):
        name_day = _FILENAME_DATE_RE.search(posixpath.basename(candidate))
        parsed_day = _parse_iso_day(name_day.group(0)) if name_day else None
        if days is None or parsed_day is None or parsed_day not in days:
            continue
        info = await _file_info(backend, candidate)
        if not info.exists or info.mtime_epoch is None:
            continue
        # The same tolerance as the artifact floor: a variant written 2s
        # before the recorded window start (clock skew) is this run's.
        if info.mtime_epoch < since_epoch - MTIME_TOLERANCE_SECONDS:
            continue
        if best is None or info.mtime_epoch > best[1].mtime_epoch:
            best = (candidate, info)
    return best


async def _resolve_real_path(
    backend: Any, raw_path: str
) -> tuple[str | None, str | None]:
    """``(resolved_file, resolved_root)`` — the RAW path as the caller spelled
    it (NOT normpath'd first: ``research/hop/../report.md`` must resolve
    through the symlink, which a pre-collapsed spelling would hide — audit r2
    #4) and the workspace root's real path, both resolved IN the sandbox
    (``realpath`` under the ``cd <workspace>`` prefix, so symlinks are
    followed; no ``-e`` — the dev mac's BSD realpath lacks it, and existence
    is the artifact check's own job anyway). ``(None, None)`` when the backend
    cannot execute or the resolution fails — the caller then falls back to
    string validation and says so."""
    file_out = await _run_command(backend, f"realpath -- {shlex.quote(raw_path)}")
    root_out = await _run_command(backend, "realpath -- .")

    def _last_line(out: tuple[int, str]) -> str | None:
        lines = [ln.strip() for ln in out[1].splitlines() if ln.strip()]
        return lines[-1] if lines else None

    if file_out is None or file_out[0] != 0:
        return None, None
    if root_out is None or root_out[0] != 0:
        return None, None
    return _last_line(file_out), _last_line(root_out)


def _anchor_real_path(
    resolved_file: str, resolved_root: str, workspace_dir: str | None
) -> str:
    """A spelling of the resolved REAL file that later checks (``wc``/``stat``/
    reads) use, so validation and every subsequent check speak about the same
    file. Anchored under the workspace_dir spelling when one is known (the
    same file even when workspace_dir itself contains symlinked segments);
    the resolved absolute path otherwise."""
    if not workspace_dir:
        return resolved_file
    if resolved_file == resolved_root:
        return workspace_dir
    if resolved_file.startswith(resolved_root + "/"):
        return posixpath.join(workspace_dir, resolved_file[len(resolved_root) + 1 :])
    return resolved_file


async def _validate_explicit_artifact_path(
    explicit: str, template: str, backend: Any
) -> tuple[str | None, str | None, str | None]:
    """``(gap, note, checked_path)`` for an explicitly passed ``path_param``
    value; gap and note both None means the path is fit to be judged, and
    ``checked_path`` is the spelling every later check of this artifact uses.

    An explicit path names the file the agent says it actually wrote, so it
    must be the same kind of product the contract declares. The string checks
    (inside the workspace, the template's top-level directory, the template's
    suffix) run once on the ORIGINAL spelling; the real path is then resolved
    IN the sandbox from that original spelling (symlinks and ``..`` followed)
    and the same containment/shape checks run again on the resolved path
    against the workspace's REAL root — anything else is a gap, never a
    silent fallback to the dated template. When the sandbox cannot resolve,
    the string checks stand, the note says so, and ``checked_path`` is the
    original spelling (no root to anchor a real-path spelling against)."""
    workspace_dir = getattr(backend, "workspace_dir", None)
    if not isinstance(workspace_dir, str):
        workspace_dir = None
    rel = _workspace_relative(explicit, workspace_dir)
    template_root = template.split("/", 1)[0] if "/" in template else ""
    template_suffix = posixpath.splitext(template)[1]
    if rel.startswith("/") or rel == ".." or rel.startswith("../"):
        return (
            f"显式交付路径越出工作区（{explicit}），无法核对；"
            "下一步：传入当前工作区内的实际交付文件。",
            None,
            None,
        )
    explicit_root = rel.split("/", 1)[0] if "/" in rel else ""
    if template_root and explicit_root != template_root:
        return (
            f"显式交付路径 {explicit} 不在契约声明的 {template_root}/ 下，无法核对；"
            f"下一步：传入 {template_root}/ 下的实际交付文件。",
            None,
            None,
        )
    if template_suffix and posixpath.splitext(rel)[1] != template_suffix:
        return (
            f"显式交付路径 {explicit} 的扩展名须为 {template_suffix}"
            "（与契约声明一致），无法核对。",
            None,
            None,
        )

    resolved_file, resolved_root = await _resolve_real_path(backend, explicit)
    if resolved_file is None or resolved_root is None:
        return (
            None,
            f"显式交付路径 {explicit} 未能解析真实路径（沙箱无法执行 realpath 或"
            "文件不存在），仅做了字符串校验。",
            explicit,
        )
    if resolved_file != resolved_root and not resolved_file.startswith(
        resolved_root + "/"
    ):
        return (
            f"显式交付路径 {explicit} 解析后的真实路径越出当前工作区"
            f"（符号链接指向 {resolved_file}），无法核对；"
            "下一步：传入工作区内的实际交付文件。",
            None,
            None,
        )
    resolved_rel = (
        resolved_file[len(resolved_root) + 1 :] if resolved_file != resolved_root else ""
    )
    resolved_top = resolved_rel.split("/", 1)[0] if resolved_rel else ""
    if template_root and resolved_top != template_root:
        return (
            f"显式交付路径 {explicit} 解析后的真实文件不在契约声明的 {template_root}/ 下"
            f"（指向 {resolved_file}），无法核对。",
            None,
            None,
        )
    if template_suffix and posixpath.splitext(resolved_rel)[1] != template_suffix:
        return (
            f"显式交付路径 {explicit} 解析后的真实文件扩展名须为 {template_suffix}"
            f"（指向 {resolved_file}），无法核对。",
            None,
            None,
        )
    # 无 workspace_dir 可锚定真实路径拼写时（真实后端总有），退回原始拼写——
    # 校验解析的就是这个拼写，仍是同一个文件。
    checked = (
        _anchor_real_path(resolved_file, resolved_root, workspace_dir)
        if workspace_dir
        else explicit
    )
    return None, None, checked or explicit


_ISO_DATE_TOKEN_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def _derive_monthly_review_params(params: dict[str, Any]) -> dict[str, Any]:
    """Always derive ``prev_month`` from ``params['end']`` when present."""
    raw_end = str(params.get("end") or "").strip()[:10]
    if not raw_end:
        return params
    try:
        end_date = date.fromisoformat(raw_end)
    except ValueError:
        return params
    if end_date.month == 1:
        prev_year, prev_m = end_date.year - 1, 12
    else:
        prev_year, prev_m = end_date.year, end_date.month - 1
    out = dict(params)
    out["prev_month"] = f"{prev_year:04d}-{prev_m:02d}"
    return out


async def _is_first_weekly_of_month(
    backend: Any, params: dict[str, Any], date_param: str
) -> bool:
    """Return True when no completed weekly review exists earlier in ``end``'s month."""
    raw_date = str(params.get(date_param) or "").strip()[:10]
    if not raw_date:
        return False
    try:
        end_date = date.fromisoformat(raw_date)
    except ValueError:
        return False

    home_dir = str(params.get("home_dir") or "dalton").strip().rstrip("/")
    draft_dirs = [f"{home_dir}/drafts" if home_dir and home_dir != "." else "drafts"]
    if "dalton/drafts" not in draft_dirs:
        draft_dirs.append("dalton/drafts")

    month_prefix = f"{end_date.year:04d}-{end_date.month:02d}-"
    weekly_re = re.compile(r"(?:^|/)(\d{4}-\d{2}-\d{2})-weekly\.md$")
    candidate_paths: list[str] = []
    glob_supported = False
    for d_dir in draft_dirs:
        matched = await _glob(backend, f"{d_dir}/{month_prefix}*-weekly.md")
        if matched is not None:
            glob_supported = True
            candidate_paths.extend(matched)

    if not glob_supported:
        for d_dir in draft_dirs:
            for day_num in range(1, end_date.day):
                candidate_paths.append(
                    f"{d_dir}/{month_prefix}{day_num:02d}-weekly.md"
                )

    seen_paths: set[str] = set()
    for p in candidate_paths:
        if p in seen_paths or p.endswith(SIDECAR_SUFFIXES):
            continue
        seen_paths.add(p)
        m = weekly_re.search(p)
        if not m:
            continue
        try:
            cand_date = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if (
            cand_date.year == end_date.year
            and cand_date.month == end_date.month
            and cand_date < end_date
        ):
            info = await _file_info(backend, p)
            if info.exists and info.size > 0:
                return False
    return True


async def _check_period_in_artifact(
    backend: Any, path: str, text: str | None
) -> str | None:
    """Verify that a sector-delta artifact is non-empty and states the covered period."""
    if path.endswith(".json"):
        if text is None or not text.strip():
            return (
                f"增量状态文件为空或无法读取（{path}）；"
                "下一步：运行 collect_sector.py commit 写入包含 `since` 与 `until` 的状态文件后重查。"
            )
        try:
            doc = json.loads(text)
        except ValueError:
            return f"增量状态文件不可解析（{path}）；下一步：重写合法 JSON 并包含 `since` 与 `until`。"
        if not isinstance(doc, dict):
            return f"增量状态文件结构异常（{path}）；下一步：重写为 JSON 对象并包含 `since` 与 `until`。"
        since_val = str(doc.get("since") or "").strip()[:10]
        until_val = str(doc.get("until") or "").strip()[:10]
        try:
            if not since_val or not until_val:
                raise ValueError("missing since/until")
            date.fromisoformat(since_val)
            date.fromisoformat(until_val)
        except ValueError:
            return (
                f"增量状态文件 {path} 未写明本轮覆盖的期间（缺少合法的 `since` 与 `until` 起止日期）；"
                "下一步：在状态文件中写明本轮覆盖的期间（`since` 与 `until`）后重查。"
            )
        return None

    if text is None or not text.strip():
        return (
            f"增量笔记为空或无法读取（{path}）；"
            "下一步：写入非空增量笔记并写明本轮覆盖的期间（`since` → `until`）。"
        )

    expected_since = ""
    expected_until = ""
    last_run_text = await _read_text(backend, "research/tracker/last_run.json")
    if last_run_text:
        try:
            lr_doc = json.loads(last_run_text)
            if isinstance(lr_doc, dict):
                expected_since = str(lr_doc.get("since") or "").strip()[:10]
                expected_until = str(lr_doc.get("until") or "").strip()[:10]
        except ValueError:
            pass
    found_dates = _ISO_DATE_TOKEN_RE.findall(text)
    if expected_since and expected_until:
        if expected_since not in text or expected_until not in text:
            return (
                f"增量笔记 {path} 未写明本轮覆盖的期间（需写明起止日期 `{expected_since}` → `{expected_until}`）；"
                "下一步：在增量笔记中写明本轮覆盖的期间后重查。"
            )
        return None
    if len(set(found_dates)) < 2 and len(found_dates) < 2:
        return (
            f"增量笔记 {path} 未写明本轮覆盖的期间（需写明起止日期 `since` → `until`）；"
            "下一步：在增量笔记中写明本轮覆盖的期间后重查。"
        )
    return None


def _check_scan_dates_status_in_jsonl(path: str, text: str | None) -> list[str]:
    """Verify that the earnings-calendar scan JSONL is non-empty and every date is confirmed or marked 待确认."""
    if text is None or not text.strip():
        return [
            f"日历扫描文件为空（{path}）；下一步：逐家扫描并将结果写入 {path}。"
        ]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return [
            f"日历扫描文件为空（{path}）；下一步：逐家扫描并将结果写入 {path}。"
        ]
    if len(lines) == 1:
        try:
            only_row = json.loads(lines[0])
        except ValueError:
            only_row = None
        if (
            isinstance(only_row, dict)
            and str(only_row.get("status") or "").strip().lower() == "empty_scan"
            and only_row.get("eligible_count") in (None, 0)
            and not str(only_row.get("ticker") or "").strip()
            and not str(
                only_row.get("earnings_date")
                or only_row.get("date")
                or only_row.get("tentative_date")
                or ""
            ).strip()
        ):
            return []
    gaps: list[str] = []
    for idx, raw_line in enumerate(lines, start=1):
        try:
            row = json.loads(raw_line)
        except ValueError:
            gaps.append(
                f"日历扫描文件 {path} 第 {idx} 行不是合法 JSON；下一步：修复损坏行后重查。"
            )
            continue
        if not isinstance(row, dict):
            gaps.append(
                f"日历扫描文件 {path} 第 {idx} 行不是 JSON 对象；下一步：修复后重查。"
            )
            continue
        ticker_label = str(row.get("ticker") or f"第{idx}行")
        status = str(row.get("status") or "").strip().lower()
        date_val = str(
            row.get("earnings_date") or row.get("date") or row.get("tentative_date") or ""
        ).strip()
        date_status = str(row.get("date_status") or "").strip().lower()
        confidence = str(row.get("confidence") or "").strip().lower()
        notes = str(row.get("notes") or row.get("note") or "").strip()
        if status in ("already_reported", "reported", "scan_failed"):
            continue
        if date_val:
            is_confirmed = (
                status in ("confirmed", "announced+high", "announced")
                or date_status == "confirmed"
            ) and (
                status == "confirmed"
                or date_status == "confirmed"
                or confidence == "high"
            ) and date_status not in ("estimated", "unknown", "unannounced", "待确认") and confidence not in ("estimated", "low", "medium")
            is_pending_marked = (
                (
                    status in ("pending", "estimated", "announced+medium", "tentative")
                    or date_status in ("estimated", "待确认")
                )
                and confidence != "high"
                and (
                    status in ("estimated", "announced+medium", "tentative")
                    or confidence in ("estimated", "low", "medium")
                    or date_status in ("estimated", "待确认")
                    or bool(row.get("tentative_sources"))
                    or ("待确认" in notes and "未标待确认" not in notes)
                )
            )
            if not (is_confirmed or is_pending_marked):
                gaps.append(
                    f"日历扫描文件 {path} 中 {ticker_label} 的日期（{date_val}）未标明确认或待确认"
                    "（每条带日期的记录要么官方确认写 `status=\"confirmed\"`，要么标为待确认写 `status=\"pending\"` 且 `confidence=\"estimated\"` 或在 `notes` 注明“待确认”，或已发布写 `status=\"already_reported\"`）；"
                    "下一步：核实并标明每个日期的确认或待确认状态后重查。"
                )
        else:
            if status == "confirmed" or date_status == "confirmed":
                gaps.append(
                    f"日历扫描文件 {path} 中 {ticker_label} 标为 `status=\"confirmed\"` 但缺少 `earnings_date`；"
                    "下一步：在 `earnings_date` 补齐官方日期，或将 `status` 改为 `\"pending\"`（待确认）/ `\"not_announced\"`（未公布）。"
                )
            elif status not in ("pending", "not_announced", "already_reported", "reported", "scan_failed"):
                gaps.append(
                    f"日历扫描文件 {path} 中 {ticker_label} 的 `status` 未按规范标明（当前为 `{status}`）；"
                    "下一步：将 `status` 填写为 `\"confirmed\"`、`\"pending\"`（待确认）、`\"already_reported\"`、`\"not_announced\"` 或 `\"scan_failed\"`。"
                )
    return gaps


async def _check_artifact(
    backend: Any,
    artifact: dict[str, Any],
    params: dict[str, Any],
    since_epoch: int | None = None,
) -> tuple[list[str], list[str], dict[str, str]]:
    """(missing, warnings, resolved) for one declared artifact. Everything
    required that cannot be verified lands in missing; only SKILL-optional
    artifacts degrade their failures to warnings. ``resolved`` maps the
    TEMPLATE-rendered path to the concrete file the check actually judged
    (explicit ``path_param`` spellings and variant matches included), so the
    closing checks can speak about the same file."""
    missing: list[str] = []
    warnings: list[str] = []
    resolved: dict[str, str] = {}
    params = _derive_monthly_review_params(params)
    name = artifact["path"]

    def _report(message: str) -> None:
        (warnings if _optional(artifact) else missing).append(message)

    if artifact.get("requires_param") and not params.get(artifact["requires_param"]):
        return missing, warnings, resolved

    first_of_month_param = artifact.get("requires_first_of_month")
    if first_of_month_param and not await _is_first_weekly_of_month(
        backend, params, str(first_of_month_param)
    ):
        return missing, warnings, resolved

    condition = artifact.get("requires_json")
    if condition:
        # An unreadable state file is 无法核对, never "condition not met":
        # skipping would let a lost material=yes pass without its note.
        state_path = render_template(condition["json"], params)
        status, state_text = await _read_text_diagnosed(backend, state_path)
        if status == "missing":
            _report(f"条件文件不存在（{state_path}），无法判定是否要求 {name}；下一步：重跑写它的步骤。")
            return missing, warnings, resolved
        if status != "ok" or state_text is None:
            _report(f"条件文件读取出错（{state_path}），无法核对 {name}，请重试。")
            return missing, warnings, resolved
        try:
            state = json.loads(state_text)
        except ValueError:
            _report(f"条件文件不可解析（{state_path}），无法核对 {name}，请重试。")
            return missing, warnings, resolved
        if not isinstance(state, dict):
            _report(f"条件文件结构异常（{state_path}），无法核对 {name}，请重试。")
            return missing, warnings, resolved
        # A missing or non-string field is 无法核对, never "condition not met":
        # {"run_id": ...} without material would otherwise skip the note and
        # still read as done.
        field = condition["field"]
        value = state.get(field)
        if not isinstance(value, str):
            _report(
                f"条件文件缺少字符串字段 {field}（{state_path}），"
                f"无法判定是否要求 {name}；下一步：重跑写它的步骤。"
            )
            return missing, warnings, resolved
        allowed = condition.get("allowed_values")
        if allowed and value not in allowed:
            _report(
                f"条件文件字段 {field}={value!r} 不在允许值 {'/'.join(allowed)}"
                f"（{state_path}），无法判定是否要求 {name}；下一步：重跑写它的步骤。"
            )
            return missing, warnings, resolved
        if value != condition["equals"]:
            return missing, warnings, resolved

    concrete: list[str] | None
    problems: list[str] = []
    # The template spelling the closing checks render themselves; the file
    # judged here may be an explicit ``path_param`` path or a variant match.
    template_path: str | None = None
    explicit_used = False
    if artifact.get("derive"):
        concrete, problems = await _derived_artifact_paths(backend, artifact, params)
        for problem in problems:
            _report(problem)
        if concrete is None or not concrete:
            return missing, warnings, resolved
    else:
        template_path = render_template(artifact["path"], params)
        # An explicitly passed path (``path_param``) is what the agent says it
        # actually wrote; the dated template is only the conventional spelling.
        # Its shape is validated against the template first — a blessing of an
        # unrelated file must fail, not silently check the template instead.
        explicit_key = artifact.get("path_param")
        explicit = str(params.get(explicit_key) or "").strip() if explicit_key else ""
        if explicit:
            explicit_used = True
            concrete = [render_template(explicit, params)]
            explicit_problem, explicit_note, checked_path = (
                await _validate_explicit_artifact_path(concrete[0], template_path, backend)
            )
            if explicit_problem is not None:
                _report(explicit_problem)
                return missing, warnings, resolved
            if explicit_note is not None:
                warnings.append(explicit_note)
            if checked_path:
                # 校验解析的是这个文件，后续 wc/stat 等检查就说同一个文件
                #（解析后的真实路径的锚定拼写）。
                concrete = [checked_path]
        else:
            concrete = [template_path]

    if artifact.get("glob"):
        matches = await _glob(backend, concrete[0])
        if matches is None:
            _report(f"当前环境无法执行 glob（{name}），无法核对，请重试。")
            return missing, warnings, resolved
        # Sidecars ride beside each target by the tools' stem convention, and
        # a ``cluster-*.md`` pattern matches ``cluster-a.md.language.md`` just
        # as well — they never count toward a deliverable's own minimum.
        matches = [m for m in matches if not m.endswith(SIDECAR_SUFFIXES)]
        need = artifact.get("min_count", 1)
        if len(matches) < need:
            _report(
                f"产物 {name} 需要 ≥{need} 个匹配，实际 {len(matches)} 个；"
                "下一步：补齐缺失的支线/清单文件。"
            )
            return missing, warnings, resolved
        targets = matches
        versions = [_version_of(path) for path in matches]
        if all(v is not None for v in versions):
            # One final model: the max-VERSION match is the file every check
            # (mtime, size) speaks about — never an mtime-picked one.
            targets = [matches[versions.index(max(versions))]]
        elif artifact.get("modified_on"):
            _report(f"无法从匹配名解析版本号以确定最终文件（{name}），无法核对，请重试。")
            return missing, warnings, resolved
    else:
        targets = concrete

    # Freshness, two regimes:
    # - ``fresh_this_run`` artifacts (a wake skill's note / draft /
    #   predictions.json / last_run.json — the run's own deliverables) must be
    #   written inside this run's window however their path resolved, or a
    #   same-day rerun passes on the earlier round's files. ``modified_on:
    #   "today"`` on such an artifact IS the window start (UTC midnight only
    #   when even the window is unknown); ``"as_of"`` keeps its calendar day
    #   when it starts later.
    # - Everything else keeps the pre-window rules (existence / min_bytes /
    #   day anchors): a legitimately reused file — dalton-publish's approved
    #   draft, a workflow-resume carry-over — is judged on its content, not on
    #   which round last touched it.
    modified_on = artifact.get("modified_on")
    if modified_on not in (None, "today", "as_of"):
        missing.append(f"契约字段 modified_on 非法（{name}：{modified_on!r}），请修契约。")
        return missing, warnings, resolved
    fresh = bool(artifact.get("fresh_this_run"))
    run_floor = (
        since_epoch - MTIME_TOLERANCE_SECONDS
        if (fresh and since_epoch is not None)
        else None
    )
    floor_epoch, floor_label = run_floor, "本轮开始时间"
    if modified_on == "today" and floor_epoch is None:
        floor_epoch, floor_label = (
            int(_today_start_utc().timestamp()),
            "today 锚定日",
        )
    elif modified_on == "as_of":
        anchor = params.get("as_of") or params.get("release_date") or params.get("end")
        day = str(anchor) if anchor else None
        try:
            base = (
                datetime.fromisoformat(f"{day}T00:00:00+00:00")
                if day
                else _today_start_utc()
            )
            as_of_floor = int(base.timestamp())
        except ValueError:
            as_of_floor = int(_today_start_utc().timestamp())
        if as_of_floor > (floor_epoch if floor_epoch is not None else -1):
            floor_epoch, floor_label = as_of_floor, "as_of 锚定日"

    for path in targets:
        if explicit_used and template_path is not None:
            resolved[template_path] = path
        info = await _file_info(backend, path)
        # A stale template file is not this run's writing either: the run may
        # have written the variant spelling instead, so the variant search
        # runs for an out-of-window template file exactly as for a missing one.
        stale_template = bool(
            fresh
            and run_floor is not None
            and artifact.get("variant_glob")
            and info.exists
            and (info.mtime_epoch is None or info.mtime_epoch < run_floor)
        )
        if (not info.exists or stale_template) and not explicit_used:
            variant = await _run_written_variant(
                backend, artifact, params, path, since_epoch
            )
            if variant is not None:
                # The dated template guessed a different day than the file the
                # run wrote; judge the file that exists, by this run's window.
                path, info = variant
            elif not info.exists:
                if artifact.get("variant_glob"):
                    _report(
                        f"产物文件不存在：{path}，也未找到符合条件的 "
                        f"{artifact['variant_glob']}（文件名日期须为本轮 as_of 或"
                        "美东业务日、mtime 须在本轮窗口内）；"
                        "下一步：写入该阶段交付物后重查。"
                    )
                else:
                    _report(f"产物文件不存在：{path}。下一步：补齐该阶段交付物后重查。")
                continue
            # Stale template, no qualifying variant: the floor check below
            # reports it with the expected path.
        if template_path is not None:
            # Later checks (check_draft, language review, sidecars) render the
            # template again; point them at the file this run actually wrote.
            resolved[template_path] = path
        if artifact.get("min_bytes") and info.size < artifact["min_bytes"]:
            _report(
                f"产物文件过小（{path}，{info.size} 字节 < {artifact['min_bytes']}），"
                "疑似占位。下一步：写满该交付物。"
            )
        if first_of_month_param:
            monthly_text = (
                info.text if info.text is not None else await _read_text(backend, path)
            )
            if monthly_text is None or not monthly_text.strip():
                _report(
                    f"月度复盘归档文件为空（{path}）；下一步：写入非空的月度复盘归档后重查。"
                )
        if floor_epoch is not None:
            if info.mtime_epoch is None:
                _report(f"无法读取文件时间（{path}），本轮写入未核对，请重试。")
            elif info.mtime_epoch < floor_epoch:
                _report(
                    f"产物文件不是本轮写的（{path}，mtime 早于{floor_label}）；"
                    f"期望路径：{template_path or path}；"
                    "下一步：本轮重写该文件后重查。"
                )
        marker = artifact.get("end_marker")
        if marker:
            text = info.text if info.text is not None else await _read_text(backend, path)
            if text is None or marker not in text:
                _report(
                    f"产物文件缺少完成标记 {marker}：{path}。下一步：补齐内容并写上标记。"
                )
        if artifact.get("requires_period"):
            period_text = (
                info.text if info.text is not None else await _read_text(backend, path)
            )
            period_err = await _check_period_in_artifact(backend, path, period_text)
            if period_err:
                _report(period_err)
        if artifact.get("requires_scan_dates_status"):
            scan_text = (
                info.text if info.text is not None else await _read_text(backend, path)
            )
            for scan_err in _check_scan_dates_status_in_jsonl(path, scan_text):
                _report(scan_err)
        # Sidecars live beside each target the way check_draft writes them
        # (draft stem + suffix), so a contract names only the draft path.
        for sidecar in artifact.get("sidecars") or []:
            sidecar_path = _derived_sidecar(path, sidecar["suffix"])
            sidecar_info = await _file_info(backend, sidecar_path)
            if not sidecar_info.exists:
                _report(f"产物文件不存在：{sidecar_path}。下一步：补齐该阶段交付物后重查。")
            elif sidecar_info.size < sidecar.get("min_bytes", 1):
                _report(
                    f"产物文件过小（{sidecar_path}，{sidecar_info.size} 字节 "
                    f"< {sidecar['min_bytes']}），疑似占位。下一步：写满该交付物。"
                )
    return missing, warnings, resolved


async def _check_knowledge_versions(
    workspace_id: str, docs: list[str], since: datetime
) -> dict[str, bool]:
    """doc → whether a ``source='tool'`` version exists at/after ``since``.

    Raises on a query failure — the caller reports 无法核对 rather than
    letting a dead database read as "no versions"."""
    found: dict[str, bool] = {doc: False for doc in docs}
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT DISTINCT doc_key
                FROM dalton_knowledge_versions
                WHERE workspace_id = %s
                  AND doc_key = ANY(%s)
                  AND source = 'tool'
                  AND created_at >= %s
                """,
                (workspace_id, docs, since),
            )
            for row in await cur.fetchall():
                found[str(row[0])] = True
    return found


def _verdict_row_matches(
    row: dict[str, Any],
    kinds: list[str] | None,
    triggers: list[str] | None,
) -> bool:
    """Filter against the real ``dalton_verdicts`` columns: ``word`` is the
    five-word verdict, ``trigger_kind`` the trigger class."""
    word = row.get("word")
    if kinds and word not in kinds:
        return False
    if triggers and row.get("trigger_kind") not in triggers:
        return False
    return True


def _row_payoff_assessment(row: dict[str, Any]) -> dict[str, Any] | None:
    """The row's ``payload.payoff_assessment``; legacy rows answer None."""
    payload = row.get("payload")
    payoff = payload.get("payoff_assessment") if isinstance(payload, dict) else None
    return payoff if isinstance(payoff, dict) else None


async def _check_verdicts(
    workspace_id: str,
    *,
    kinds: list[str] | None = None,
    triggers: list[str] | None = None,
    since: datetime,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    """This run's own verdicts, not the workspace's.

    ``dalton_verdicts`` records ``conversation_thread_id``/``run_id`` on every
    insert (see ``insert_verdict``), so when the matched rows carry ids only
    THIS thread's verdict closes this check — a sibling task's same-window
    verdict on the same workspace must not. Rows with no ids at all (legacy
    writes) fall back to the contract's declared ``verdict_trigger`` kinds,
    the only attribution that data supports; a contract declaring none keeps
    the kinds-only match for them."""
    from src.dalton.database import verdicts as verdicts_db

    rows = await verdicts_db.list_verdicts(workspace_id, limit=200, since=since)
    matched = [row for row in rows if _verdict_row_matches(row, kinds, triggers)]
    if thread_id:
        if any(row.get("conversation_thread_id") for row in matched):
            own_thread = str(thread_id)
            return [
                row
                for row in matched
                if str(row.get("conversation_thread_id") or "") == own_thread
            ]
        if triggers:
            return [
                row for row in matched if row.get("trigger_kind") in set(triggers)
            ]
    return matched


def _as_trigger_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


async def _thread_run_dirs(backend: Any, thread_id: str | None) -> tuple[set[str], set[str]]:
    """``(all run dirs, finished run dirs)`` on this thread.

    A run is any directory holding its launch snapshot (workflow.js), a
    journal or a status.json: the snapshot write can fail without stopping
    the run, and status.json only appears when it finalizes, so no single
    file proves a run's presence. Any scan failure raises ``_CannotVerify``."""
    prefix = _thread_prefix(thread_id)
    found: set[str] = set()
    finished: set[str] = set()
    for pattern, suffix in (
        ("*/workflow.js", "/workflow.js"),
        ("*/journal/*.json", None),
        ("*/status.json", "/status.json"),
    ):
        matches = await _glob(backend, f"{prefix}{pattern}")
        if matches is None:
            raise _CannotVerify(f"无法扫描本线程的运行目录（{pattern}）")
        for path in matches:
            if suffix is None:
                run_dir = path.split("/journal/", 1)[0]
            else:
                run_dir = path.rsplit(suffix, 1)[0]
            found.add(run_dir)
            if suffix == "/status.json":
                finished.add(run_dir)
    return found, finished


async def _latest_run_dir(
    backend: Any, workflow: str, thread_id: str | None = None
) -> str | None:
    """The newest run directory of ``workflow`` on this workspace (status.json
    carries name + updated_at), or None when nothing can be established."""
    matches = await _glob(backend, f"{_thread_prefix(thread_id)}*/status.json")
    if matches is None:
        raise _CannotVerify("无法扫描运行目录（status.json）")
    best_dir: str | None = None
    best_stamp = -1.0
    for path in matches:
        # An unreadable, unparsable or empty status.json may be the newest
        # run's; skipping it would fall back to an older pass, so it blocks
        # the check. Only a readable file whose ``name`` names a DIFFERENT
        # workflow is safely skipped.
        text = await _read_text(backend, path)
        try:
            doc = json.loads(text) if text else None
        except ValueError:
            raise _CannotVerify(f"运行状态文件无法读取或已损坏：{path}，请传 run_id")
        if not isinstance(doc, dict):
            raise _CannotVerify(f"运行状态文件无法读取或已损坏：{path}，请传 run_id")
        name = doc.get("name")
        if not isinstance(name, str):
            raise _CannotVerify(
                f"运行状态文件缺少 name，无法判断是否本次 workflow 的 run：{path}，请传 run_id"
            )
        if name != workflow:
            continue
        stamp = doc.get("updated_at")
        if isinstance(stamp, (int, float)) and stamp > best_stamp:
            best_stamp = float(stamp)
            best_dir = path.rsplit("/status.json", 1)[0]
    return best_dir


async def _resolve_located_run_dir(
    backend: Any,
    workflow: str,
    run_id: str | None,
    thread_id: str | None,
    *,
    allow_terminated_manual: bool = False,
) -> tuple[str | None, str | None]:
    """Locate the single authoritative run directory for ``(workflow, run_id, thread_id)``
    so ``status.json``, ``journal/*.json``, and ``args.json`` all resolve from the
    exact same directory.

    Returns ``(run_dir, error_message)``. Raises ``_CannotVerify`` when scanning
    the thread's ``status.json`` files fails or hits a corrupt status record.
    """
    if isinstance(run_id, str) and run_id.strip():
        return await _verify_explicit_run_dir(
            backend,
            workflow,
            run_id.strip(),
            thread_id,
            allow_terminated_manual=allow_terminated_manual,
        )
    if not thread_id:
        return None, None
    latest = await _latest_run_dir(backend, workflow, thread_id)
    return latest, None


async def _read_run_args_checked(
    backend: Any, run_dir: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Read and parse ``<run_dir>/args.json`` with explicit error diagnostics."""
    args_path = f"{run_dir}/args.json"
    status, text = await _read_text_diagnosed(backend, args_path)
    if status == "error":
        return None, f"启动记录读取失败（{args_path}）"
    if status == "missing" or text is None or not text.strip():
        return None, f"启动记录缺失或为空（{args_path}）"
    try:
        doc = json.loads(text)
    except ValueError:
        return None, f"启动记录已损坏，无法解析 JSON（{args_path}）"
    if not isinstance(doc, dict):
        return None, f"启动记录结构异常，非 JSON 对象（{args_path}）"
    return doc, None


_DEEP_UPDATE_REQUIRED_ARGS: tuple[str, ...] = (
    "ticker",
    "quarter",
    "workspace_dir",
    "release_date",
)


def _validate_deep_run_args(
    doc: dict[str, Any],
    caller_params: dict[str, Any],
    args_path: str,
) -> str | None:
    """Validate ``earnings-deep-update`` launch ``args.json`` required fields,
    types, and consistency with closing ``caller_params``.

    An empty object ``{}`` or a record missing/mistyping required fields or
    disagreeing with closing parameters MUST fail verification rather than
    letting the closing check take the no-model branch."""
    missing_or_invalid: list[str] = []
    for key in _DEEP_UPDATE_REQUIRED_ARGS:
        val = doc.get(key)
        if not isinstance(val, str) or not val.strip():
            missing_or_invalid.append(key)
    if missing_or_invalid:
        fields = "、".join(missing_or_invalid)
        return (
            f"深度链启动记录（{args_path}）缺少或类型异常的必填字段：{fields}；"
            "无法确认启动参数，完成核对不予放行。"
        )
    if "model_path" in doc and doc["model_path"] is not None:
        if not isinstance(doc["model_path"], str):
            return (
                f"深度链启动记录（{args_path}）的 model_path 类型异常"
                f"（期望字符串或 null，实际为 {type(doc['model_path']).__name__}），"
                "完成核对不予放行。"
            )
    for key in _DEEP_UPDATE_REQUIRED_ARGS:
        launched_s = doc[key].strip()
        raw_caller = caller_params.get(key)
        if not isinstance(raw_caller, str) or not raw_caller.strip():
            continue
        caller_s = raw_caller.strip()
        if key == "ticker":
            same = launched_s.upper() == caller_s.upper()
        elif key == "workspace_dir":
            same = posixpath.normpath(launched_s) == posixpath.normpath(caller_s)
        else:
            same = launched_s == caller_s
        if not same:
            return (
                f"收尾参数 {key}（{caller_s!r}）与本次运行启动记录"
                f"（{args_path} 中的 {launched_s!r}）不一致，完成核对不予放行。"
            )
    return None


async def _run_args_doc(
    backend: Any, workflow: str, run_id: str | None, thread_id: str | None
) -> dict[str, Any] | None:
    """Read this run's ``args.json`` object (named ``run_id`` or latest run of ``workflow``)."""
    try:
        run_dir, _err = await _resolve_located_run_dir(backend, workflow, run_id, thread_id)
    except _CannotVerify:
        return None
    if run_dir is None:
        return None
    doc, _args_err = await _read_run_args_checked(backend, run_dir)
    return doc


def _parse_run_dir_identity(run_dir: str | None) -> tuple[str | None, str | None]:
    """Extract ``(short_thread_id, run_id)`` from ``.agents/threads/<short>/workflows/<run_id>``."""
    if not isinstance(run_dir, str) or not run_dir:
        return None, None
    parts = [p for p in run_dir.strip("/").split("/") if p]
    for i, part in enumerate(parts):
        if part == "threads" and i + 3 < len(parts) and parts[i + 2] == "workflows":
            return parts[i + 1], parts[i + 3]
    return None, None


async def _verify_run_status_record(
    backend: Any,
    run_dir: str,
    *,
    workflow: str,
    run_id: str | None = None,
    thread_id: str | None = None,
    allow_missing: bool = False,
) -> bool:
    """Verify via the server-written ``status.json`` run record that ``run_dir``
    matches ``workflow`` and the resolved ``(short_thread_id, run_id)`` identity.

    ``allow_missing`` accepts a run dir whose ``status.json`` was never written
    (the driver's write is best effort); a present but mismatching record is
    still rejected."""
    dir_thread, dir_run = _parse_run_dir_identity(run_dir)
    if not dir_thread or not dir_run:
        return False
    if run_id is not None and dir_run != str(run_id).strip():
        return False
    if thread_id is not None and dir_thread != str(thread_id)[:8]:
        return False
    status_text = await _read_text(backend, f"{run_dir}/status.json")
    if not status_text:
        return allow_missing
    try:
        status_doc = json.loads(status_text)
    except ValueError:
        return False
    if not isinstance(status_doc, dict):
        return False
    if status_doc.get("name") != workflow:
        return False
    if status_doc.get("run_id") != dir_run:
        return False
    return True


async def _load_run_args_with_dir(
    backend: Any,
    workflow: str,
    run_id: str | None,
    thread_id: str | None,
    *,
    allow_missing_status: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read the server-written ``args.json`` snapshot and its resolved run dir
    after verifying workflow name and run identity against ``status.json``."""
    dirs: list[str]
    if run_id:
        if thread_id:
            dirs = [f"{_thread_prefix(thread_id)}{run_id}"]
        else:
            matches = await _glob(backend, f".agents/threads/*/workflows/{run_id}/args.json")
            dirs = [m.rsplit("/args.json", 1)[0] for m in (matches or [])]
    else:
        if not thread_id:
            return None, None
        try:
            latest = await _latest_run_dir(backend, workflow, thread_id)
        except _CannotVerify:
            return None, None
        dirs = [latest] if latest else []
    verified_matches: list[tuple[dict[str, Any], str]] = []
    for run_dir in dirs:
        if not await _verify_run_status_record(
            backend,
            run_dir,
            workflow=workflow,
            run_id=run_id,
            thread_id=thread_id,
            allow_missing=allow_missing_status,
        ):
            continue
        text = await _read_text(backend, f"{run_dir}/args.json")
        if not text:
            continue
        try:
            doc = json.loads(text)
        except ValueError:
            continue
        if isinstance(doc, dict):
            verified_matches.append((doc, run_dir))
    if len(verified_matches) != 1:
        return None, None
    return verified_matches[0]


async def _load_run_args(
    backend: Any, workflow: str, run_id: str | None, thread_id: str | None
) -> dict[str, Any] | None:
    """Read the server-written ``args.json`` snapshot for this run, or None when unavailable.

    Used for argument inheritance (``as_of``), so a run whose ``status.json``
    write failed still keeps its arguments; the internal-memory skip reads
    through ``_load_run_args_with_dir`` with the strict status check."""
    doc, _ = await _load_run_args_with_dir(
        backend, workflow, run_id, thread_id, allow_missing_status=True
    )
    return doc


async def _run_args_as_of(
    backend: Any, workflow: str, run_id: str | None, thread_id: str | None
) -> str | None:
    """The effective ``as_of`` recorded in this run's ``args.json``.

    Resolution mirrors the run checks: the named run when ``run_id`` was
    passed, else the thread's latest run of the same workflow. The date is
    read, never recomputed — the launch path's trading-day default is what
    the run's artifacts are keyed on. An unreadable record inherits nothing;
    the missing-parameter check then names the gap honestly.
    """
    doc = await _load_run_args(backend, workflow, run_id, thread_id)
    if not isinstance(doc, dict):
        return None
    as_of = doc.get("as_of")
    if isinstance(as_of, str) and as_of.strip() and as_of.strip() != "latest":
        return as_of.strip()
    return None


async def _run_args_model_path(
    backend: Any, workflow: str, run_id: str | None, thread_id: str | None
) -> str | None:
    """The ``model_path`` recorded in this run's ``args.json`` (used by ``company-model``
    so closing routing hits the same sector single-track pass-through as launch, §8.8 #5)."""
    doc = await _run_args_doc(backend, workflow, run_id, thread_id)
    if not doc:
        return None
    model_path = doc.get("model_path")
    if isinstance(model_path, str) and model_path.strip():
        return model_path.strip()
    return None


def _apply_run_internal_memory_decision(
    contract: dict[str, Any],
    run_args: dict[str, Any] | None,
    *,
    run_dir: str | None = None,
    run_id: str | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Align `topic-research` contract ONLY with a verified server-signed launch decision.

    Never trusts unsigned or tampered `args.json` fields, never honors a skip when
    legacy `researchdata_bridge` is enabled, and binds verification to the resolved
    `(short_thread_id, run_id)` so a skip snapshot from another run cannot be replayed.
    """
    if contract.get("name") != "topic-research" or not isinstance(run_args, dict):
        return contract
    from src.dalton.content_assembly import (
        verify_topic_research_guidepoint_decision,
        verify_topic_research_internal_memory_decision,
    )

    dir_thread, dir_run = _parse_run_dir_identity(run_dir)
    if not dir_thread or not dir_run:
        return contract
    if thread_id and dir_thread != str(thread_id)[:8]:
        return contract
    if run_id and dir_run != str(run_id).strip():
        return contract
    verified_internal = verify_topic_research_internal_memory_decision(
        run_args.get("internal_memory_decision"),
        short_thread_id=dir_thread,
        run_id=dir_run,
        workflow_name=str(contract.get("name") or ""),
    )
    verified_guidepoint = verify_topic_research_guidepoint_decision(
        run_args.get("guidepoint_decision"),
        short_thread_id=dir_thread,
        run_id=dir_run,
        workflow_name=str(contract.get("name") or ""),
    )
    skip_suffixes: list[str] = []
    if verified_internal is not None and verified_internal["run"] is False:
        skip_suffixes.append("/internal-memory.md")
    if verified_guidepoint is not None and verified_guidepoint["run"] is False:
        skip_suffixes.append("/guidepoint.md")
    if not skip_suffixes:
        return contract

    pruned = dict(contract)
    new_stages = []
    for stage in contract.get("stages") or []:
        if isinstance(stage, dict) and isinstance(stage.get("artifacts"), list):
            stage_copy = dict(stage)
            stage_copy["artifacts"] = [
                art
                for art in stage["artifacts"]
                if not (
                    isinstance(art, dict)
                    and any(
                        str(art.get("path") or "").endswith(suffix)
                        for suffix in skip_suffixes
                    )
                )
            ]
            new_stages.append(stage_copy)
        else:
            new_stages.append(stage)
    pruned["stages"] = new_stages
    return pruned


async def _review_records_from_journals(
    backend: Any, journals: list[str]
) -> list[dict[str, Any]]:
    """Every review-labeled dispatch record across ``journals``, oldest first
    (``recorded_at`` then ``seq``); raises ``_CannotVerify`` on any read or
    parse failure."""
    records: list[tuple[float, int, dict[str, Any]]] = []
    for path in journals:
        status, text = await _read_text_diagnosed(backend, path)
        if status == "error":
            raise _CannotVerify(f"运行日志读取失败（{path}），请重试")
        if status == "missing" or text is None:
            raise _CannotVerify(f"运行日志消失（{path}），请重试")
        try:
            doc = json.loads(text)
        except ValueError:
            raise _CannotVerify(f"运行日志不可解析（{path}），请重试")
        if not isinstance(doc, dict):
            raise _CannotVerify(f"运行日志结构异常（{path}），请重试")
        for entry in doc.get("dispatches") or []:
            if not isinstance(entry, dict):
                continue
            label = str(entry.get("label") or "")
            if not _REVIEW_LABEL_RE.search(label):
                continue
            records.append(
                (float(entry.get("recorded_at") or 0), int(entry.get("seq") or 0), entry)
            )
    records.sort(key=lambda item: (item[0], item[1]))
    return [entry for _, _, entry in records]


async def _collect_review_records(
    backend: Any,
    workflow: str,
    run_id: str | None,
    thread_id: str | None,
    *,
    allow_terminated_manual: bool = False,
    run_ctx: _VerifiedRunContext | None = None,
) -> list[dict[str, Any]]:
    """Every review-labeled dispatch record of THIS run, oldest first. Any
    scan/parse failure raises ``_CannotVerify``; locating the run follows
    ``_find_run_review_pass`` (including its unfinished-run refusal)."""
    if not run_id and not thread_id:
        raise _CannotVerify("缺少线程身份（thread_id 与 run_id 均未提供），无法定位本次 run")
    prefix = _thread_prefix(thread_id)
    eff_allow_term = (
        run_ctx.allow_terminated_manual if run_ctx is not None else allow_terminated_manual
    )
    if run_id:
        rid = run_id.strip()
        if run_ctx is not None and run_ctx.run_id == rid:
            if run_ctx.run_dir_error:
                raise _CannotVerify(run_ctx.run_dir_error)
            target_dir = run_ctx.run_dir or f"{prefix}{rid}"
        else:
            resolved_dir, err = await _verify_explicit_run_dir(
                backend,
                workflow,
                rid,
                thread_id,
                allow_terminated_manual=eff_allow_term,
            )
            if err and eff_allow_term:
                raise _CannotVerify(err)
            target_dir = resolved_dir or f"{prefix}{rid}"
        journals = await _glob(backend, f"{target_dir}/journal/*.json")
        if journals is None:
            raise _CannotVerify("无法扫描本次 run 的运行日志（journal）")
    else:
        all_dirs, finished = await _thread_run_dirs(backend, thread_id)
        if all_dirs - finished:
            # An unfinished run may be the current one; falling back to an
            # older finished run could accept a pass the new run has revised.
            raise _CannotVerify(
                "本线程有未结束的 workflow run，无法确定本次 run；请传 run_id（.progress.json 或无模型运行的 .progress.no-model.json 里的 run_id）"
            )
        run_dir = await _latest_run_dir(backend, workflow, thread_id)
        if run_dir is None:
            raise _CannotVerify("找不到本次 workflow 的 run 目录（无 run_id 且无 status.json）")
        journals = await _glob(backend, f"{run_dir}/journal/*.json")
        if journals is None:
            raise _CannotVerify("无法扫描运行日志（journal）")
    return await _review_records_from_journals(backend, journals)


async def _find_run_review_pass(
    backend: Any,
    workflow: str,
    run_id: str | None,
    draft_path: str | None,
    thread_id: str | None = None,
    *,
    allow_terminated_manual: bool = False,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[bool, str]:
    """(passed, reason): the LAST review record of THIS run must be a pass,
    and its recorded draft hash must equal the CURRENT draft's hash —
    computed here from the file, never taken from the model's word."""
    if not run_id and not thread_id:
        return False, "缺少线程身份（thread_id 与 run_id 均未提供），无法定位本次 run"
    if not run_id:
        # The two unlocatable-run outcomes return False (the caller names the
        # next step); every scan/parse failure below still raises, exactly as
        # before the helper existed.
        all_dirs, _finished = await _thread_run_dirs(backend, thread_id)
        if all_dirs - _finished:
            return False, "本线程有未结束的 workflow run，无法确定本次 run；请传 run_id（.progress.json 或无模型运行的 .progress.no-model.json 里的 run_id）"
        run_dir = await _latest_run_dir(backend, workflow, thread_id)
        if run_dir is None:
            return False, "找不到本次 workflow 的 run 目录（无 run_id 且无 status.json），无法核对审稿"
    records = await _collect_review_records(
        backend,
        workflow,
        run_id,
        thread_id,
        allow_terminated_manual=allow_terminated_manual,
        run_ctx=run_ctx,
    )
    if not records:
        return False, "本次 run 的运行日志里没有任何审稿/复审记录"
    last = records[-1]
    if last.get("status") != "ok":
        return False, f"最后一次审稿派发未成功（status={last.get('status')!r}），需重跑"
    result = last.get("result")
    # The shared reviewer contract (publish/review.py): items must cover 1–9
    # and a pass with must_fix reads as revise — the same rules the driver
    # enforced when the child answered and the workflows judge in JS.
    contract_error = reviewer_reply_error(result)
    if contract_error:
        return False, f"最后一次审稿输出无效：{contract_error}；需重审"
    verdict = effective_review_verdict(result)
    if verdict != "pass":
        summary = result.get("summary") if isinstance(result, dict) else None
        return False, f"本次 run 最后一条审稿结论是 {verdict!r}，不是 pass{('：' + str(summary)) if summary else ''}"

    if draft_path:
        status, text = await _read_text_diagnosed(backend, draft_path)
        if status != "ok" or text is None:
            raise _CannotVerify(f"被审草稿读取失败（{draft_path}），无法核对审稿哈希")
        current = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # The binding is caller-side: the driver hashed the draft named by the
        # dispatch's reviewDraft opt and stamped it on the journal record. A
        # hash inside the result would be the model's word and is not read.
        recorded = last.get("draft_sha256")
        if not isinstance(recorded, str) or not _SHA256_RE.match(recorded):
            return False, (
                "这条审稿记录没有记下被审草稿的哈希（通常是旧版运行留下的记录），"
                "无法确认它审的是当前草稿，需要对当前草稿重新审稿"
            )
        if recorded != current:
            return False, (
                f"审稿针对的是旧草稿：记录哈希 {recorded[:12]}…，当前 {draft_path} "
                f"哈希 {current[:12]}…，需重新审稿"
            )
    return True, ""


def _is_manual(params: dict[str, Any]) -> bool:
    value = params.get("manual")
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return value is True


async def _find_manual_review_pass(
    backend: Any, sidecar: str, draft_path: str | None
) -> tuple[bool, str]:
    """(passed, reason) for the manual path: the reviewer JSON the analyst
    saved at ``sidecar`` — one object or a list (the last entry is the final
    word) — must be a valid reviewer reply whose ``draft_sha256`` (written by
    the saving analyst, never the reviewer's echo) equals the CURRENT draft's
    hash, computed here, exactly as the journal check demands."""
    status, text = await _read_text_diagnosed(backend, sidecar)
    if status == "error":
        raise _CannotVerify(f"手动审稿记录读取失败（{sidecar}），请重试")
    if status == "missing" or text is None:
        return False, (
            f"手动降级路径没有审稿记录 {sidecar}；下一步：派 dalton-reviewer 审最终稿，"
            "原样保存它返回的 JSON（含 verdict〔pass 通过 / revise 需修订 / block 不得发布〕/"
            "summary/items 覆盖 1–9 项/must_fix〔必改项〕/nice_to_have〔可选改进项〕，"
            "若有 files 随回复保存，审稿人不回填哈希）到该路径，并把送审的这份最终稿的 sha256 写入 "
            "draft_sha256 字段"
        )
    try:
        doc = json.loads(text)
    except ValueError:
        return False, f"手动审稿记录不可解析（{sidecar}），需重新保存审稿 JSON"
    if isinstance(doc, list):
        doc = doc[-1] if doc else None
    if not isinstance(doc, dict):
        return False, f"手动审稿记录结构异常（{sidecar}），需为审稿 JSON 对象"
    # The same contract as the journal path: 1–9 covered, pass+must_fix is
    # revise. The analyst-computed draft_sha256 field does not bother the
    # contract check (ReviewVerdict tolerates it).
    contract_error = reviewer_reply_error(doc)
    if contract_error:
        return False, f"手动审稿输出无效：{contract_error}；需重审并重新保存"
    verdict = effective_review_verdict(doc)
    if verdict != "pass":
        summary = doc.get("summary")
        return False, f"手动审稿记录的最后结论是 {verdict!r}，不是 pass{('：' + str(summary)) if summary else ''}"
    if not draft_path:
        return False, "契约未声明被审草稿，无法核对手动审稿哈希"
    status, draft_text = await _read_text_diagnosed(backend, draft_path)
    if status != "ok" or draft_text is None:
        raise _CannotVerify(f"被审草稿读取失败（{draft_path}），无法核对审稿哈希")
    current = hashlib.sha256(draft_text.encode("utf-8")).hexdigest()
    recorded = doc.get("draft_sha256")
    if not isinstance(recorded, str) or not _SHA256_RE.match(recorded):
        return False, (
            f"手动审稿记录 {sidecar} 里没有 64 位十六进制的被审草稿哈希（draft_sha256，"
            "由保存审稿 JSON 的你计算并写入，审稿人不回填）；下一步：如果这次审稿审的就是当前最终稿，"
            "把它的 sha256 补进该字段后重新保存；审稿之后改过草稿的，先对当前最终稿重新审稿再保存"
        )
    if recorded != current:
        return False, (
            f"手动审稿针对的是旧草稿：记录哈希 {recorded[:12]}…，当前 {draft_path} "
            f"哈希 {current[:12]}…，需重新审稿"
        )
    return True, ""


async def _review_pass(
    backend: Any,
    contract: dict[str, Any],
    review: dict[str, Any],
    params: dict[str, Any],
    run_id: str | None,
    draft_path: str | None,
    thread_id: str | None,
    *,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[bool, str]:
    """Route the review check: the run journal whenever a workflow run exists
    for this thread (or run_id names one) — even with ``manual`` set — and
    the manual sidecar when ``manual`` is set AND either no run exists or
    an explicit terminated modeling run is being continued manually."""
    if _is_manual(params) and not run_id:
        if not thread_id:
            return False, "缺少线程身份（thread_id 与 run_id 均未提供），无法确认本线程没有 workflow run"
        # "No run" must be proven, not inferred from a missing status.json: a
        # run writes workflow.js at launch and status.json only when it
        # finalizes, so an in-flight or crashed run has the former only. Any
        # run directory on this thread routes to the journal.
        try:
            all_dirs, _finished = await _thread_run_dirs(backend, thread_id)
        except _CannotVerify:
            return False, "无法扫描本线程的 workflow 运行目录，手动审稿记录不予采信"
        if not all_dirs:
            template = review.get("manual_sidecar")
            if not template:
                return False, "契约未声明手动审稿记录路径（manual_sidecar），手动路径无法核对审稿"
            return await _find_manual_review_pass(
                backend, render_template(template, params), draft_path
            )
    allow_term = (
        run_ctx.allow_terminated_manual
        if run_ctx is not None
        else _allow_terminated_manual(contract["name"], params, run_id)
    )
    if allow_term and isinstance(run_id, str) and run_id.strip():
        rid = run_id.strip()
        if run_ctx is not None and run_ctx.run_id == rid:
            if run_ctx.run_dir_error or run_ctx.run_dir is None:
                return False, run_ctx.run_dir_error or f"找不到指定 run_id（{rid}）的已终止运行目录"
        else:
            rdir, err = await _verify_explicit_run_dir(
                backend,
                contract["name"],
                rid,
                thread_id,
                allow_terminated_manual=True,
            )
            if err or rdir is None:
                return False, err or f"找不到指定 run_id（{rid}）的已终止运行目录"
        passed, reason = await _find_run_review_pass(
            backend,
            contract["name"],
            run_id,
            draft_path,
            thread_id,
            allow_terminated_manual=True,
            run_ctx=run_ctx,
        )
        if passed:
            return True, ""
        template = review.get("manual_sidecar")
        if template:
            m_passed, m_reason = await _find_manual_review_pass(
                backend, render_template(template, params), draft_path
            )
            if m_passed:
                return True, ""
            return False, f"{reason}；{m_reason}"
        return False, reason
    return await _find_run_review_pass(
        backend,
        contract["name"],
        run_id,
        draft_path,
        thread_id,
        allow_terminated_manual=allow_term,
        run_ctx=run_ctx,
    )


def _derived_sidecar(path: str, suffix: str) -> str:
    # Same stem convention as `src.dalton.publish.service._derive_sidecar_paths`.
    if path.endswith(".md"):
        return f"{path[:-3]}{suffix}"
    return f"{path}{suffix}"


def _sidecar_path(draft: str) -> str:
    return _derived_sidecar(draft, ".audit.md")


_LEGACY_IC_HEADING_RE = re.compile(r"^#{1,3}\s*一、\s*12\s*问初筛", re.MULTILINE)
_IC_SAVED_VERSION_RE = re.compile(
    r"^已保存\s*thesis\s*版本\s*(\d+)(?:$|[；;])", re.IGNORECASE
)
_IC_QUESTIONS_HEADING_RE = re.compile(
    r"^#{1,6}\s*(?:(?:\d+[.、)]|[（(]\d+[)）]|\*+|_+)\s*)*Q(1[0-2]|[1-9])\b",
    re.MULTILINE | re.IGNORECASE,
)
_IC_BODY_Q_ITEM_RE = re.compile(
    r"^\s*(?:(?:#{1,6}|[-*+•]|\d+[.、)]|[（(]\d+[)）]|\*+|_+)\s*)*Q(1[0-2]|[1-9])(?:\b|[.、：:\s*_)）])",
    re.MULTILINE | re.IGNORECASE,
)
_IC_H2_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_IC_HEADING_NUM_PREFIX_RE = re.compile(r"^(?:[一二三四五六七八九十]+、|\d+[.、])\s*")

_LEGACY_IC_REQUIRED_SECTIONS: tuple[str, ...] = (
    "一、12 问初筛",
    "二、",
    "三、",
    "四、",
    "五、",
    "六、",
    "七、",
    "八、",
    "引用",
)


def _normalize_ic_heading(raw: str) -> str:
    cleaned = raw.strip().strip("*_").strip()
    cleaned = _IC_HEADING_NUM_PREFIX_RE.sub("", cleaned)
    return cleaned.strip().strip("*_").strip()


def is_legacy_initial_coverage_text(text: str | None) -> bool:
    """Whether ``text`` carries the legacy ``一、12 问初筛`` heading at line start
    (the same ``/^#{1,3}\\s*一、\\s*12\\s*问初筛/m`` rule ``workflow.js`` uses)."""
    return bool(text is not None and _LEGACY_IC_HEADING_RE.search(text))


def _extract_underwriting_summary_version(summary_text: str | None) -> int | None:
    """Extract version number ``N`` from fixed first-line header ``已保存 thesis 版本 N``
    of ``underwriting-summary.md``, or ``None`` if absent or uncommitted."""
    if not summary_text:
        return None
    nonempty_lines = [ln.strip() for ln in summary_text.splitlines() if ln.strip()]
    if not nonempty_lines:
        return None
    first_line = nonempty_lines[0]
    if (
        "没有保存成功" in first_line
        or "不能写进正文" in first_line
        or "尚未保存" in first_line
    ):
        return None
    m = _IC_SAVED_VERSION_RE.match(first_line)
    if not m:
        return None
    version = int(m.group(1))
    return version if version >= 1 else None


async def _is_legacy_initial_coverage_draft(
    backend: Any,
    params: dict[str, Any],
    resolved: dict[str, str],
    *,
    run_id: str | None = None,
    thread_id: str | None = None,
) -> bool:
    """True only when the current draft on disk carries the legacy ``一、12 问初筛``
    heading AND this run started with that legacy draft already on disk
    (recorded in the last ``status == "ok"`` entry of ``草稿探测.json``)."""
    draft_template = render_template("drafts/{as_of}-initial-coverage.md", params)
    target_draft = resolved.get(draft_template, draft_template)
    draft_text = await _read_text(backend, target_draft)
    if not is_legacy_initial_coverage_text(draft_text):
        return False
    try:
        journals = await _locate_run_journals(
            backend, "initial-coverage", run_id, thread_id
        )
    except _CannotVerify:
        journals = None
    if journals is not None:
        probe_paths = [p for p in journals if p.endswith("/journal/草稿探测.json")]
        if probe_paths:
            probe_raw = await _read_text(backend, probe_paths[0])
            if probe_raw is not None:
                try:
                    doc = json.loads(probe_raw)
                except ValueError:
                    return False
                dispatches = doc.get("dispatches") if isinstance(doc, dict) else None
                if isinstance(dispatches, list) and dispatches:
                    ok_entries = [
                        entry
                        for entry in dispatches
                        if isinstance(entry, dict)
                        and entry.get("status") == "ok"
                        and isinstance(entry.get("result"), dict)
                    ]
                    if not ok_entries:
                        return False
                    res = ok_entries[-1]["result"]
                    recorded_draft = res.get("draft_content") or res.get(
                        "draft_headings"
                    )
                    return is_legacy_initial_coverage_text(
                        recorded_draft if isinstance(recorded_draft, str) else None
                    )
            return False
    return False


async def _check_initial_coverage_thesis_underwriting(
    backend: Any,
    params: dict[str, Any],
    resolved: dict[str, str],
    workspace_id: str | None,
) -> list[str]:
    """Verify against the server DB that ``thesis``'s latest valid version
    equals version ``N`` on the first line of ``underwriting-summary.md``,
    and carries ``underwriting`` (unless DB ``house_view.stance == 'no_view'``
    with empty ``underwriting``). No timestamp or source comparison is used."""
    if not workspace_id:
        return []
    underwriting_template = render_template(
        "research/{as_of}-ic/underwriting-summary.md", params
    )
    underwriting_path = resolved.get(underwriting_template, underwriting_template)
    underwriting_text = await _read_text(backend, underwriting_path)
    summary_version = _extract_underwriting_summary_version(underwriting_text)

    try:
        from src.dalton.database import knowledge as db_knowledge

        row = await db_knowledge.latest_valid_version(workspace_id, "thesis")
    except Exception as error:
        logger.warning(
            "dalton_check_done initial-coverage thesis.underwriting query failed",
            error=str(error),
        )
        return ["知识层 `thesis` 的赔率卡（`underwriting`）无法核对（数据库查询失败），请重试。"]
    if not isinstance(row, dict):
        return [
            "知识层 `thesis` 没有 `schema_valid=true` 的有效版本；"
            "下一步：调用 `knowledge_update(doc='thesis', ..., dry_run=False)` 写入含 `underwriting` 的有效版本。"
        ]
    db_version = row.get("version_no")
    problems: list[str] = []
    if summary_version is None:
        problems.append(
            f"赔率摘要 {underwriting_path} 第一行未记录正式保存的版本号（第一行必须固定写 `已保存 thesis 版本 N`）；"
            f"下一步：按固定格式在 {underwriting_path} 第一行写入 `已保存 thesis 版本 {db_version}`（`house_view.stance=\"no_view\"` 时写 `已保存 thesis 版本 {db_version}；暂不表态，不计算赔率`）并贴上正式保存后的赔率摘要。"
        )
    elif db_version != summary_version:
        problems.append(
            f"赔率摘要 {underwriting_path} 第一行记录的版本号（版本 {summary_version}）与数据库里 `thesis` 最新有效版本（版本 {db_version}）不一致；"
            f"下一步：以数据库最新有效版本（版本 {db_version}）的赔率摘要更新 {underwriting_path}，并确保正文赔率数字与之一致（`no_view` 时保留首行后缀「；暂不表态，不计算赔率」，只核对版本号）。"
        )
    content = row.get("content")
    if not isinstance(content, dict):
        problems.append(
            "知识层 `thesis` 内容格式无效，无法核对 `underwriting` 赔率卡；"
            f"下一步：调用 `knowledge_update(doc='thesis', ..., dry_run=False)` 重新写入，并同步更新 {underwriting_path} 首行版本号与赔率摘要。"
        )
        return problems
    house_view = content.get("house_view")
    stance = house_view.get("stance") if isinstance(house_view, dict) else None
    underwriting = content.get("underwriting")
    has_underwriting = isinstance(underwriting, dict) and bool(underwriting)
    if stance == "no_view":
        if underwriting is not None and has_underwriting:
            problems.append(
                f"知识层 `thesis` 最新有效版本（版本 {db_version}）的 `house_view.stance` 为 `\"no_view\"`，`underwriting` 必须为空；"
                f"下一步：调用 `knowledge_update(doc='thesis', ..., dry_run=False)` 修正，并同步更新 {underwriting_path} 首行版本号。"
            )
    elif not has_underwriting:
        problems.append(
            "初次覆盖要求在知识层 `thesis` 中写入 `underwriting` 赔率卡"
            f"（当前数据库版本 {db_version} 缺少非空的 `underwriting`，且 `house_view.stance` 不为 `\"no_view\"`）；"
            f"下一步：调用 `knowledge_update(doc='thesis', ..., dry_run=False)` 写入 `underwriting` 赔率卡，并同步更新 {underwriting_path} 首行版本号与赔率摘要。"
        )
    return problems


async def _check_initial_coverage_structure(
    backend: Any,
    params: dict[str, Any],
    draft_path: str | None,
    resolved: dict[str, str],
    missing: list[str],
    *,
    run_id: str | None = None,
    thread_id: str | None = None,
) -> None:
    """Validate initial-coverage's internal 12-question file, payoff summary,
    and single-track report rules (summary first H2; no 6+ Q items in body),
    while letting in-flight legacy drafts (already on disk when this run started)
    complete under the old structure rules."""
    questions_template = render_template("research/{as_of}-ic/questions.md", params)
    questions_path = resolved.get(questions_template, questions_template)
    underwriting_template = render_template(
        "research/{as_of}-ic/underwriting-summary.md", params
    )
    underwriting_path = resolved.get(underwriting_template, underwriting_template)
    target_draft = draft_path or render_template(
        "drafts/{as_of}-initial-coverage.md", params
    )
    draft_text = await _read_text(backend, target_draft)

    if draft_text is not None and await _is_legacy_initial_coverage_draft(
        backend,
        params,
        resolved,
        run_id=run_id,
        thread_id=thread_id,
    ):
        missing[:] = [
            item
            for item in missing
            if not (
                (questions_path in item or underwriting_path in item)
                and item.startswith(
                    ("产物文件不存在：", "产物文件过小（", "交付物不存在：", "交付物过小（")
                )
            )
        ]
        found_qs = {
            f"Q{int(m.group(1))}" for m in _IC_QUESTIONS_HEADING_RE.finditer(draft_text)
        }
        missing_qs = [f"Q{i}" for i in range(1, 13) if f"Q{i}" not in found_qs]
        if missing_qs:
            missing.append(
                f"旧版初次覆盖草稿 {target_draft}「一、12 问初筛」缺少题目：{'、'.join(missing_qs)}。"
            )
        raw_h2 = [m.group(1).strip() for m in _IC_H2_RE.finditer(draft_text)]
        missing_legacy = [
            sec
            for sec in _LEGACY_IC_REQUIRED_SECTIONS
            if not any(title.startswith(sec) for title in raw_h2)
        ]
        if missing_legacy:
            missing.append(
                f"旧版初次覆盖草稿 {target_draft} 缺少章节：{'、'.join(missing_legacy)}。"
            )
        return

    underwriting_text = await _read_text(backend, underwriting_path)
    if (
        underwriting_text is not None
        and _extract_underwriting_summary_version(underwriting_text) is None
    ):
        missing.append(
            f"赔率摘要 {underwriting_path} 未通过核验（第一行必须固定写 `已保存 thesis 版本 N`，"
            "不得为「尚未保存」「没有保存成功」或「不能写进正文」）；"
            f"下一步：若数据库已有正式保存的 `thesis` 有效版本，将其版本号 `N` 与赔率摘要按固定格式写入 {underwriting_path}；若尚未正式写入，先调用 `knowledge_update(doc='thesis', ..., dry_run=True)` 检查，通过后再以 `dry_run=False` 正式写入并更新 {underwriting_path}。"
        )

    questions_text = await _read_text(backend, questions_path)
    if questions_text is not None:
        found_qs = {
            f"Q{int(m.group(1))}"
            for m in _IC_QUESTIONS_HEADING_RE.finditer(questions_text)
        }
        missing_qs = [f"Q{i}" for i in range(1, 13) if f"Q{i}" not in found_qs]
        if missing_qs:
            missing.append(
                f"内部 12 问底稿 {questions_path} 缺少题目：{'、'.join(missing_qs)}"
                f"（须在内部底稿完整回答 Q1–Q12）；下一步：在 {questions_path} 中补齐缺失题目。"
            )

    if draft_text is None:
        return

    line_q_nums = {int(m.group(1)) for m in _IC_BODY_Q_ITEM_RE.finditer(draft_text)}
    if len(line_q_nums) >= 6:
        missing.append(
            f"初次覆盖报告 {target_draft} 12 问逐条写进了正文"
            f"（检测到 {len(line_q_nums)} 个不同的 Q 题号，正文不得逐条列 Q1–Q12）；"
            f"下一步：将 Q1–Q12 移入内部 12 问底稿 {questions_path}，报告正文改按章节结构展开。"
        )

    normalized_h2 = [
        _normalize_ic_heading(m.group(1)) for m in _IC_H2_RE.finditer(draft_text)
    ]
    first_h2 = normalized_h2[0] if normalized_h2 else ""
    first_h2_lower = first_h2.lower()
    is_summary_first = first_h2.startswith(
        ("摘要", "一页摘要", "投资摘要")
    ) or first_h2_lower.startswith(("summary", "executive summary"))
    if not is_summary_first:
        missing.append(
            f"初次覆盖报告 {target_draft} 的第一个二级标题必须是摘要"
            f"（接受「摘要」「一页摘要」「Summary」等开头；当前第一个二级标题为 {first_h2 or '无'!r}）；"
            f"下一步：将 {target_draft} 的第一个二级标题改为 `## 摘要`。"
        )


@dataclass(frozen=True)
class _VerifiedRunContext:
    """Single verified workflow run context shared across stage & closing gates."""

    workflow: str
    run_id: str | None
    thread_id: str | None
    allow_terminated_manual: bool
    run_dir: str | None = None
    run_dir_error: str | None = None


_MODELING_WORKFLOWS: frozenset[str] = frozenset(
    {"company-model", "earnings-deep-update", "full-coverage"}
)

_TERMINATED_MANUAL_STATUSES: frozenset[str] = frozenset(
    {"completed", "finished", "ok", "failed", "cancelled", "timed_out", "error"}
)


def _allow_terminated_manual(
    workflow: str, params: dict[str, Any], run_id: str | None
) -> bool:
    """Explicit manual continuation after a terminated modeling workflow run on this thread."""
    return bool(
        workflow in _MODELING_WORKFLOWS
        and isinstance(run_id, str)
        and run_id.strip()
        and _is_manual(params)
    )


async def _verify_explicit_run_dir(
    backend: Any,
    workflow: str,
    run_id: str,
    thread_id: str | None,
    *,
    allow_terminated_manual: bool = False,
) -> tuple[str | None, str | None]:
    """Locate an explicitly named ``run_id`` on this thread and verify its terminal ``status.json``.

    Returns ``(run_dir, None)`` when the named run exists, belongs to ``workflow``,
    and finished with a terminal completed status (or any terminal ended status when
    ``allow_terminated_manual=True`` for explicit manual continuation); otherwise
    ``(None, error_message)``. Never falls back to the manual window.
    """
    rid = run_id.strip()
    if not rid or "/" in rid or "\\" in rid or ".." in rid:
        return None, f"指定 run_id（{run_id!r}）格式非法，无法定位本线程运行目录。"

    prefix = _thread_prefix(thread_id)
    if thread_id:
        run_dir = f"{prefix}{rid}"
        status_path = f"{run_dir}/status.json"
    else:
        matches = await _glob(backend, f"{prefix}{rid}/status.json")
        if matches is None:
            return None, f"无法扫描指定 run_id（{rid}）的运行目录（status.json），请重试。"
        if not matches:
            return (
                None,
                f"找不到指定 run_id（{rid}）对应的已结束运行目录或 status.json；"
                f"请确认 run_id 来自已完成的 {workflow} 运行，不得退回手动窗口。",
            )
        if len(matches) > 1:
            return (
                None,
                f"缺少 thread_id 且存在多个同名 run_id（{rid}）运行目录，无法唯一确定本次运行。",
            )
        status_path = matches[0]
        run_dir = status_path.rsplit("/status.json", 1)[0]

    status, text = await _read_text_diagnosed(backend, status_path)
    if status == "error":
        return None, f"无法读取指定 run_id（{rid}）的状态文件（{status_path}），请重试。"
    if status == "missing" or text is None:
        return (
            None,
            f"本线程找不到指定 run_id（{rid}）的运行目录或最终状态文件（{status_path}）；"
            f"请确认 run_id 来自本线程已完成的 {workflow} 运行，不得退回手动窗口。",
        )
    try:
        doc = json.loads(text)
    except ValueError:
        return None, f"指定 run_id（{rid}）的运行状态文件已损坏（{status_path}），无法核对。"
    if not isinstance(doc, dict):
        return None, f"指定 run_id（{rid}）的运行状态文件结构异常（{status_path}），无法核对。"

    rec_name = doc.get("name")
    if rec_name != workflow:
        return (
            None,
            f"指定 run_id（{rid}）对应的工作流为 {rec_name!r}，与当前核对的 {workflow!r} 不一致。",
        )
    rec_status = str(doc.get("status") or "").strip().lower()
    if allow_terminated_manual:
        if rec_status not in _TERMINATED_MANUAL_STATUSES:
            return (
                None,
                f"指定 run_id（{rid}）的状态为 {rec_status or '未知'!r}（非已结束终态），"
                "运行尚未终止，无法按手动续做通过核对。",
            )
    elif rec_status not in ("completed", "finished", "ok"):
        return (
            None,
            f"指定 run_id（{rid}）的最终状态为 {rec_status or '未知'!r}（非 completed），"
            "无法作为已完成的运行通过核对。",
        )
    return run_dir, None


async def _resolve_model_ledger_run_context(
    backend: Any,
    workflow: str,
    params: dict[str, Any],
    run_id: str | None,
    thread_id: str | None,
    *,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[str | None, bool, list[str]]:
    """Resolve ``(expected_run_id, is_manual_path, errors)`` for ``model-verification.json`` (§3.2)."""
    if isinstance(run_id, str) and run_id.strip():
        rid = run_id.strip()
        if run_ctx is not None and run_ctx.run_id == rid:
            if run_ctx.run_dir_error:
                return rid, False, [run_ctx.run_dir_error]
            if run_ctx.run_dir is not None:
                return rid, False, []
        allow_term = (
            run_ctx.allow_terminated_manual
            if run_ctx is not None
            else _allow_terminated_manual(workflow, params, rid)
        )
        _run_dir, err = await _verify_explicit_run_dir(
            backend, workflow, rid, thread_id, allow_terminated_manual=allow_term
        )
        if err:
            return rid, False, [err]
        return rid, False, []

    manual = _is_manual(params)
    if thread_id:
        try:
            all_dirs, finished_dirs = await _thread_run_dirs(backend, thread_id)
            latest = await _latest_run_dir(backend, workflow, thread_id)
        except _CannotVerify as error:
            return None, False, [f"模型核验账本无法确认本线程运行记录（{error}），请重试。"]
        if latest:
            return posixpath.basename(latest), False, []
        unfinished = all_dirs - finished_dirs
        if unfinished:
            return (
                None,
                False,
                [
                    "本线程存在未完成的 workflow 运行目录，不能按 manual=true 放行模型核验账本；"
                    "请先完成或清理未完运行后再核对。"
                ],
            )
        if manual:
            return None, True, []
        return (
            None,
            False,
            [
                f"本线程未找到 {workflow} 的运行记录，无法核对模型核验账本的 run_id；"
                "工作流运行请传 run_id，手动降级路径请在 params 中传 manual=true。"
            ],
        )

    if manual:
        return None, True, []
    return (
        None,
        False,
        [
            "缺少线程身份（thread_id 与 run_id 均未提供），无法核对模型核验账本的 run_id；"
            "工作流运行请传 run_id，手动降级路径请在 params 中传 manual=true。"
        ],
    )


async def _resolve_full_coverage_expected_mode(
    backend: Any,
    workflow: str,
    params: dict[str, Any],
    expected_run_id: str | None,
    thread_id: str | None,
    is_manual_path: bool,
    *,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[str | None, list[str]]:
    """Resolve effective modeling mode (``build`` / ``update``) for ``full-coverage``.

    For a workflow run, reads the last ``status == "ok"`` dispatch of ``建模准备``
    from this run's journal so a tampered ``model-verification.json`` cannot
    downgrade a ``build`` run to ``update``. For a manual run, derives the mode
    only from explicit caller params (``mode`` or non-empty ``model_path``).
    """
    if workflow != "full-coverage":
        return None, []
    if is_manual_path:
        raw_mode = params.get("mode")
        if isinstance(raw_mode, str) and raw_mode.strip().lower() in ("build", "update"):
            return raw_mode.strip().lower(), []
        if raw_mode is None or (isinstance(raw_mode, str) and not raw_mode.strip()):
            return None, [
                "手动降级路径（manual=true）调用完整覆盖 dalton_check_done 时必须在 params 中显式传入 "
                "mode（'build' 或 'update'），缺失时无法核对终态建模模式与必需工作表。"
            ]
        return None, [
            f"手动降级路径（manual=true）的 params.mode 无效（{raw_mode!r}，期望 'build' 或 'update'），"
            "无法核对完整覆盖终态建模模式。"
        ]
    if not expected_run_id:
        return None, []
    allow_term = (
        run_ctx.allow_terminated_manual
        if run_ctx is not None
        else _allow_terminated_manual(workflow, params, expected_run_id)
    )
    try:
        journals = await _locate_run_journals(
            backend,
            workflow,
            expected_run_id,
            thread_id,
            allow_terminated_manual=allow_term,
            run_ctx=run_ctx,
        )
    except _CannotVerify as error:
        return None, [f"无法读取完整覆盖本次运行的建模准备记录（{error}），无法核对建模模式。"]
    if not journals:
        if allow_term:
            raw_mode = params.get("mode")
            if isinstance(raw_mode, str) and raw_mode.strip().lower() in ("build", "update"):
                return raw_mode.strip().lower(), []
            return None, [
                "手动续做已终止的完整覆盖运行时缺少建模准备记录（journal/建模准备.json），"
                "请在 params 中显式传入 mode（'build' 或 'update'）以核对终态建模模式。"
            ]
        return None, [
            "完整覆盖本次运行缺少建模准备记录（journal/建模准备.json），无法核对终态建模模式。"
        ]
    ordered = sorted(
        journals,
        key=lambda p: (0 if p.endswith("/journal/建模准备.json") else 1, p),
    )
    prep_records: list[tuple[float, int, dict[str, Any]]] = []
    for path in ordered:
        is_prep_file = path.endswith("/journal/建模准备.json")
        if not is_prep_file and prep_records:
            break
        status, text = await _read_text_diagnosed(backend, path)
        if status == "error":
            if is_prep_file:
                return None, [f"完整覆盖建模准备日志读取失败（{path}），无法核对建模模式，请重试。"]
            continue
        if status == "missing" or text is None:
            continue
        try:
            doc = json.loads(text)
        except ValueError:
            if is_prep_file:
                return None, [f"完整覆盖建模准备日志不可解析（{path}），无法核对建模模式。"]
            continue
        if not isinstance(doc, dict):
            if is_prep_file:
                return None, [f"完整覆盖建模准备日志结构异常（{path}），无法核对建模模式。"]
            continue
        for entry in doc.get("dispatches") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("label") or "") != "建模准备":
                continue
            if entry.get("status") == "ok" and isinstance(entry.get("result"), dict):
                prep_records.append(
                    (float(entry.get("recorded_at") or 0), int(entry.get("seq") or 0), entry)
                )
    if not prep_records:
        if allow_term:
            raw_mode = params.get("mode")
            if isinstance(raw_mode, str) and raw_mode.strip().lower() in ("build", "update"):
                return raw_mode.strip().lower(), []
            return None, [
                "手动续做已终止的完整覆盖运行时缺少有效的「建模准备」成功派发记录，"
                "请在 params 中显式传入 mode（'build' 或 'update'）以核对终态建模模式。"
            ]
        return None, [
            "完整覆盖本次运行缺少有效的「建模准备」成功派发记录，无法核对终态建模模式。"
        ]
    prep_records.sort(key=lambda item: (item[0], item[1]))
    raw_prep_mode = prep_records[-1][2]["result"].get("mode")
    if isinstance(raw_prep_mode, str) and raw_prep_mode.strip().lower() in ("build", "update"):
        return raw_prep_mode.strip().lower(), []
    return None, [
        f"完整覆盖本次运行「建模准备」记录的模式无效（{raw_prep_mode!r}，期望 'build' 或 'update'），无法核对终态建模模式。"
    ]


async def _check_model_verification_ledger(
    backend: Any,
    workflow: str,
    ledger_path: str,
    params: dict[str, Any],
    run_id: str | None,
    thread_id: str | None,
    since_epoch: int | None,
    *,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[str | None, bool, str | None, list[str]]:
    """Verify ``model-verification.json`` ``run_id`` / ``manual=true`` / mode & freshness (§3.2)."""
    expected_run_id, is_manual_path, ctx_errors = await _resolve_model_ledger_run_context(
        backend, workflow, params, run_id, thread_id, run_ctx=run_ctx
    )
    errors = list(ctx_errors)
    expected_mode, mode_errors = await _resolve_full_coverage_expected_mode(
        backend,
        workflow,
        params,
        expected_run_id if not ctx_errors else None,
        thread_id,
        is_manual_path,
        run_ctx=run_ctx,
    )
    errors.extend(mode_errors)

    status, text = await _read_text_diagnosed(backend, ledger_path)
    if status == "error" or text is None:
        errors.append(f"模型核验账本读取失败（{ledger_path}），无法核对 run_id，请重试。")
        return expected_run_id, is_manual_path, expected_mode, errors
    if status == "missing":
        errors.append(f"缺少模型核验账本（{ledger_path}）。")
        return expected_run_id, is_manual_path, expected_mode, errors
    try:
        doc = json.loads(text)
    except ValueError:
        errors.append(f"模型核验账本不是合法 JSON（{ledger_path}），请重新生成。")
        return expected_run_id, is_manual_path, expected_mode, errors
    if not isinstance(doc, dict):
        errors.append(f"模型核验账本结构异常（{ledger_path}），应为 JSON 对象。")
        return expected_run_id, is_manual_path, expected_mode, errors

    if expected_mode is not None:
        ledger_mode = str(doc.get("mode") or "").strip().lower()
        if ledger_mode != expected_mode:
            errors.append(
                f"模型核验账本（{ledger_path}）的模式（{ledger_mode or '缺失'!r}）"
                f"与本次运行建模准备模式（{expected_mode!r}）不一致；"
                "请按实际建模模式重新执行检查并生成终态账本。"
            )

    ledger_run_id = doc.get("run_id")
    if expected_run_id is not None:
        if ledger_run_id != expected_run_id:
            errors.append(
                f"模型核验账本（{ledger_path}）的 run_id（{ledger_run_id!r}）"
                f"与本次工作流 run_id（{expected_run_id!r}）不一致；"
                "请确认账本由本次工作流生成并传入对应的 run_id。"
            )
    elif is_manual_path:
        if ledger_run_id is not None:
            errors.append(
                f"手动降级路径（manual=true）的模型核验账本（{ledger_path}）"
                f"携带了非空 run_id（{ledger_run_id!r}），不能用其他工作流运行的旧账本顶替。"
            )
        if since_epoch is not None:
            info = await _file_info(backend, ledger_path)
            if not info.exists:
                errors.append(f"模型核验账本不存在（{ledger_path}）。")
            elif info.mtime_epoch is None:
                errors.append(
                    f"无法读取模型核验账本（{ledger_path}）修改时间，无法核对本轮手动降级时间窗口，请重试。"
                )
            elif info.mtime_epoch + MTIME_TOLERANCE_SECONDS < since_epoch:
                errors.append(
                    f"模型核验账本（{ledger_path}）不是本轮写入的（修改时间早于本轮开始时间），"
                    "请重新运行 model_check.py 生成本轮账本。"
                )

    return expected_run_id, is_manual_path, expected_mode, errors


async def _check_stages(
    contract: dict[str, Any],
    params: dict[str, Any],
    backend: Any,
    run_id: str | None,
    thread_id: str | None = None,
    since_epoch: int | None = None,
    *,
    post_done_cleanups: list[str] | None = None,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[list[str], list[str], str | None, dict[str, str]]:
    """(missing, warnings, draft, resolved): ``resolved`` maps each artifact's
    template-rendered path to the concrete file the stage check judged, for
    the closing checks to speak about the same file."""
    missing: list[str] = []
    warnings: list[str] = []
    resolved: dict[str, str] = {}
    draft_path: str | None = None
    rule = (contract.get("closing") or {}).get("check_draft")
    if rule or contract.get("draft"):
        template = (rule or {}).get("draft") or contract.get("draft")
        if template:
            draft_path = render_template(template, params)

    for stage in contract.get("stages", []):
        stage_name = stage.get("name", "")
        if stage.get("requires_param") and not params.get(stage["requires_param"]):
            continue
        stage_missing = False
        stage_ledger_path: str | None = None
        for artifact in stage.get("artifacts", []):
            gap, warn, artifact_resolved = await _check_artifact(
                backend, artifact, params, since_epoch
            )
            missing.extend(gap)
            warnings.extend(warn)
            resolved.update(artifact_resolved)
            stage_missing = stage_missing or bool(gap)
            for resolved_p in artifact_resolved.values():
                if resolved_p.endswith("/model_dump/model-verification.json") or resolved_p == "model_dump/model-verification.json":
                    stage_ledger_path = resolved_p
        if draft_path is not None and draft_path in resolved:
            draft_path = resolved[draft_path]
        ledger_expected_run_id: str | None = None
        ledger_is_manual = False
        ledger_expected_mode: str | None = None
        if stage_ledger_path is not None and not stage_missing:
            ledger_expected_run_id, ledger_is_manual, ledger_expected_mode, ledger_errors = (
                await _check_model_verification_ledger(
                    backend,
                    contract["name"],
                    stage_ledger_path,
                    params,
                    run_id,
                    thread_id,
                    since_epoch,
                    run_ctx=run_ctx,
                )
            )
            missing.extend(ledger_errors)
        for validator in stage.get("validators", []):
            try:
                command = render_command(validator["command"], params)
            except ContractError as error:
                missing.append(f"{stage_name}：{error}")
                continue
            if stage_missing:
                warnings.append(
                    f"校验命令未重跑（本阶段有产物缺失，先补文件）：{command}"
                )
                continue
            if "model_check.py verify-done" in command:
                if "--expected-workflow" not in command:
                    command = f"{command} --expected-workflow {shlex.quote(contract['name'])}"
                if ledger_expected_mode and "--expected-mode" not in command:
                    command = f"{command} --expected-mode {shlex.quote(ledger_expected_mode)}"
                if ledger_expected_run_id and "--expected-run-id" not in command:
                    command = f"{command} --expected-run-id {shlex.quote(ledger_expected_run_id)}"
                elif ledger_is_manual and "--manual" not in command:
                    command = f"{command} --manual"
                if post_done_cleanups is not None and stage_ledger_path is not None:
                    ws_arg = str(params.get("workspace_dir") or ".").strip() or "."
                    rdir_arg = posixpath.dirname(posixpath.dirname(stage_ledger_path)) or "."
                    cleanup_cmd = (
                        "python3 .agents/skills/dalton-model/scripts/model_edit.py cleanup"
                        f" --workspace-dir {shlex.quote(ws_arg)}"
                        f" --research-dir {shlex.quote(rdir_arg)}"
                    )
                    if ledger_expected_run_id:
                        cleanup_cmd = f"{cleanup_cmd} --expected-run-id {shlex.quote(ledger_expected_run_id)}"
                    elif ledger_is_manual:
                        cleanup_cmd = f"{cleanup_cmd} --manual"
                    if cleanup_cmd not in post_done_cleanups:
                        post_done_cleanups.append(cleanup_cmd)
            result = await _run_command(backend, command)
            if result is None:
                missing.append(
                    f"校验命令无法在当前环境执行（{stage_name}）：{command}；无法核对，请重试。"
                )
                continue
            code, output = result
            expect = validator.get("expect")
            mode = validator.get("pass_when", "exit_zero")
            passed = code == 0
            if mode == "output_contains":
                passed = expect in output
            elif mode == "output_not_contains":
                passed = expect not in output
            if not passed:
                missing.append(
                    f"校验未通过（{stage_name}）：{command} → 退出码 {code}。"
                    f"输出尾部：{output[-_VALIDATOR_OUTPUT_CHARS:]!r}。"
                    "下一步：按输出修到通过。"
                )
        review = stage.get("review")
        if review:
            try:
                passed, reason = await _review_pass(
                    backend,
                    contract,
                    review,
                    params,
                    run_id,
                    draft_path,
                    thread_id,
                    run_ctx=run_ctx,
                )
            except _CannotVerify as error:
                missing.append(
                    f"阶段「{stage_name}」审稿结论无法核对（{error}），请重试。"
                )
                continue
            if not passed:
                missing.append(
                    f"阶段「{stage_name}」要求本次 run 的最终审稿结论为 pass，未通过：{reason}。"
                )
    if contract.get("name") == "initial-coverage":
        await _check_initial_coverage_structure(
            backend,
            params,
            draft_path,
            resolved,
            missing,
            run_id=run_id,
            thread_id=thread_id,
        )
    return missing, warnings, draft_path, resolved


async def _conditional_knowledge_docs(
    backend: Any,
    contract: dict[str, Any],
    params: dict[str, Any],
) -> tuple[list[str], list[str], list[str]]:
    """(docs_all, docs_any, problems) demanded by JSON-conditional rules.

    A rule's state file that cannot be read or parsed is a problem (无法
    核对), never a skipped condition."""
    docs_all: list[str] = []
    docs_any: list[str] = []
    problems: list[str] = []
    for rule in (contract.get("closing") or {}).get("knowledge_docs_if_json") or []:
        path = render_template(rule["json"], params)
        status, text = await _read_text_diagnosed(backend, path)
        if status == "error" or (status == "ok" and text is None):
            problems.append(f"条件文件读取出错（{path}），无法核对，请重试。")
            continue
        if status == "missing":
            problems.append(f"条件文件不存在（{path}），无法核对条件，请重跑该步骤。")
            continue
        try:
            doc = json.loads(text or "")
        except ValueError:
            problems.append(f"条件文件不可解析（{path}），请重试。")
            continue
        when = rule.get("when") or {}
        triggered = False
        if "field" in when and "equals" in when:
            field = when["field"]
            value = doc.get(field) if isinstance(doc, dict) else None
            # Same fail-closed rule as a requires_json artifact condition: a
            # missing or out-of-domain value cannot stand in for "not met".
            if not isinstance(value, str):
                problems.append(
                    f"条件文件缺少字符串字段 {field}（{path}），无法核对条件，请重跑该步骤。"
                )
                continue
            allowed = when.get("allowed_values")
            if allowed and value not in allowed:
                problems.append(
                    f"条件文件字段 {field}={value!r} 不在允许值 {'/'.join(allowed)}"
                    f"（{path}），无法核对条件，请重跑该步骤。"
                )
                continue
            triggered = value == when["equals"]
        elif when.get("any_gt"):
            total = 0
            if isinstance(doc, dict):
                for field in when["any_gt"]:
                    value = doc.get(field)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        total += value
            triggered = total > 0
        if triggered:
            docs_all.extend(rule.get("docs") or [])
            docs_any.extend(rule.get("docs_any") or [])
    return docs_all, docs_any, problems


async def _closing_since(
    backend: Any,
    workflow: str,
    params: dict[str, Any],
    run_id: str | None,
    thread_id: str | None,
    conversation_run_id: str | None = None,
    *,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[datetime, list[str]]:
    """The closing checks' freshness window and any gap from fixing it.

    Audit #20: the window starts at THIS run's first dispatch (the earliest
    journal ``recorded_at``), so versions written during the run always count,
    whatever timezone it crossed; the manual path (no run) falls back to the
    current turn's start, else the ``as_of`` day's start in America/New_York.
    A journal that exists but cannot be read is a gap (fail-closed), with the
    manual window as the best-effort floor the remaining checks still run
    against.
    """
    allow_term = (
        run_ctx.allow_terminated_manual
        if run_ctx is not None
        else _allow_terminated_manual(workflow, params, run_id)
    )
    try:
        _files, run_start = await _collect_run_dispatch_files(
            backend,
            workflow,
            run_id,
            thread_id,
            allow_terminated_manual=allow_term,
            run_ctx=run_ctx,
        )
    except _CannotVerify as error:
        manual_epoch, gap = await _manual_window_or_gap(
            params, thread_id, conversation_run_id
        )
        if gap:
            return datetime.fromtimestamp(manual_epoch, tz=timezone.utc), gap
        since = datetime.fromtimestamp(manual_epoch, tz=timezone.utc)
        return since, [f"知识层时间窗口无法核对（{error}），请重试。"]
    if run_start is not None:
        return datetime.fromtimestamp(run_start, tz=timezone.utc), []
    manual_epoch, gap = await _manual_window_or_gap(
        params, thread_id, conversation_run_id
    )
    since = datetime.fromtimestamp(manual_epoch, tz=timezone.utc)
    return since, gap or []


async def _check_closing(
    contract: dict[str, Any],
    params: dict[str, Any],
    backend: Any,
    workspace_id: str | None,
    user_id: str | None,
    run_id: str | None = None,
    thread_id: str | None = None,
    *,
    conversation_run_id: str | None = None,
    since: datetime | None = None,
    since_gaps: list[str] | None = None,
    resolved: dict[str, str] | None = None,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[list[str], list[str], str]:
    missing: list[str] = []
    warnings: list[str] = []
    resolved_map = resolved or {}
    closing = contract.get("closing") or {}
    if since is None:
        since, since_gaps = await _closing_since(
            backend,
            contract["name"],
            params,
            run_id,
            thread_id,
            conversation_run_id,
            run_ctx=run_ctx,
        )
    missing.extend(since_gaps or [])
    since_label = since.date().isoformat()

    docs_all = list(closing.get("knowledge_docs", []))
    docs_any = list(closing.get("knowledge_docs_any", []))
    for doc, param in (closing.get("knowledge_docs_requires_param") or {}).items():
        if params.get(param):
            docs_all.append(doc)
    # Sector-branch docs (codex r1 #1/#5): decided by the workspace's coverage
    # identity, never by params.subject_kind — a caller could omit or lie about
    # it and dodge the sector deliverables. A claimed value that CONTRADICTS
    # the identity is an explicit failure, not a silent correction; an
    # identity that cannot be resolved fails closed (无法核对, retry).
    sector_docs = closing.get("knowledge_docs_if_sector") or []
    if sector_docs:
        if not workspace_id:
            missing.append(
                "无 workspace_id，无法按工作区覆盖身份核对行业分支知识层，请重试。"
            )
        else:
            try:
                profile = await resolve_workspace_profile(workspace_id)
            except Exception as error:
                logger.warning(
                    "dalton_check_done coverage identity query failed",
                    workspace_id=workspace_id,
                    error=str(error),
                )
                profile = None
                missing.append(
                    "工作区覆盖身份无法核对（行业分支要求无法判定），请重试；"
                    f"待核对：{'、'.join(sector_docs)}。"
                )
            if profile is not None:
                claimed = str(params.get("subject_kind") or "").strip().lower()
                if claimed in ("sector", "company"):
                    actual = PROFILE_SECTOR if profile == PROFILE_SECTOR else "company"
                    if claimed != actual:
                        missing.append(
                            f"params.subject_kind={claimed!r} 与本工作区覆盖身份"
                            f"（{actual}）冲突；完成契约按身份核对，请更正参数后重查。"
                        )
                if profile == PROFILE_SECTOR:
                    docs_all.extend(sector_docs)
    cond_all, cond_any, cond_problems = await _conditional_knowledge_docs(
        backend, contract, params
    )
    docs_all.extend(cond_all)
    docs_any.extend(cond_any)
    missing.extend(cond_problems)

    if (docs_all or docs_any) and not workspace_id:
        missing.append(
            "无 workspace_id，知识层版本无法核对（需在公司工作区线程调用），请重试。"
        )
    elif docs_all or docs_any:
        try:
            found = await _check_knowledge_versions(
                workspace_id, docs_all + docs_any, since
            )
        except Exception as error:
            logger.warning(
                "dalton_check_done knowledge version query failed", error=str(error)
            )
            missing.append(
                "知识层版本无法核对（数据库查询失败），请重试；"
                f"待核对：{'、'.join(dict.fromkeys(docs_all + docs_any))}。"
            )
            found = None
        if found is not None:
            is_new_ic = contract.get(
                "name"
            ) == "initial-coverage" and not await _is_legacy_initial_coverage_draft(
                backend,
                params,
                resolved_map,
                run_id=run_id,
                thread_id=thread_id,
            )
            for doc in dict.fromkeys(docs_all):
                if is_new_ic and doc == "thesis":
                    continue
                if not found[doc]:
                    missing.append(
                        f"知识层 {doc} 自 {since_label} 起没有 `source=tool` 的新版本；"
                        "下一步：用 `knowledge_update` 写入。"
                    )
            if docs_any and not any(found[doc] for doc in docs_any):
                missing.append(
                    f"知识层 {'、'.join(docs_any)} 自 {since_label} 起"
                    "均无 `source=tool` 新版本（至少需要其一）；下一步：用 `knowledge_update` 写入。"
                )
            if is_new_ic:
                missing.extend(
                    await _check_initial_coverage_thesis_underwriting(
                        backend,
                        params,
                        resolved_map,
                        workspace_id,
                    )
                )

    kinds = closing.get("verdict_kinds_any")
    verdict_rows: list[dict[str, Any]] = []
    triggers = _as_trigger_list(closing.get("verdict_trigger"))
    if kinds and not workspace_id:
        missing.append("无 workspace_id，verdict 无法核对（需在公司工作区线程调用），请重试。")
    elif kinds:
        try:
            verdict_rows = await _check_verdicts(
                workspace_id,
                kinds=kinds,
                triggers=triggers,
                since=since,
                thread_id=thread_id,
            )
            if not verdict_rows:
                trigger_note = (
                    f"（trigger_kind={'/'.join(triggers)}）" if triggers else ""
                )
                missing.append(
                    f"自 {since_label} 起没有符合条件的 verdict{trigger_note}，"
                    f"需 word ∈ {'/'.join(kinds)}；"
                    "下一步：用 knowledge_append_verdict 写入。"
                )
        except Exception as error:
            logger.warning("dalton_check_done verdict query failed", error=str(error))
            missing.append("verdict 无法核对（数据库查询失败），请重试。")

    conditional_docs = closing.get("knowledge_docs_any_unless_no_change") or []
    if conditional_docs and verdict_rows:
        # Only reachable once this round's verdicts were read: a failed or
        # empty verdict query is already its own missing entry above.
        missing.extend(
            await _check_knowledge_unless_no_change(
                workspace_id, conditional_docs, verdict_rows, since
            )
        )

    material_req = closing.get("material_verdict_requires")
    if isinstance(material_req, dict) and verdict_rows:
        candidates = verdict_rows
        if conversation_run_id:
            candidates = [
                row
                for row in verdict_rows
                if str(row.get("run_id") or "") == str(conversation_run_id)
            ]
        latest = candidates[0] if candidates else None
        if latest is not None:
            latest_word = (
                str(latest.get("word") or "").strip()
                or str(latest.get("verdict") or "").strip()
            ).upper()
            latest_progress = str(latest.get("progress") or "none").strip().lower()
            latest_payoff = _row_payoff_assessment(latest)
            is_material = (
                (bool(latest_word) and latest_word != "NO_CHANGE")
                or (latest_progress not in ("", "none"))
                or (
                    isinstance(latest_payoff, dict)
                    and latest_payoff.get("changed") is True
                    and latest_payoff.get("reason") == "price_crossed_band"
                )
            )
            if is_material:
                for art in material_req.get("artifacts") or []:
                    if not isinstance(art, dict):
                        continue
                    art_missing, art_warnings, art_resolved = await _check_artifact(
                        backend, art, params, since_epoch=int(since.timestamp())
                    )
                    missing.extend(art_missing)
                    warnings.extend(art_warnings)
                    resolved_map.update(art_resolved)
                req_docs_any = list(material_req.get("docs_any") or [])
                if req_docs_any:
                    if not workspace_id:
                        missing.append(
                            "无 workspace_id，知识层版本无法核对（需在工作区线程调用），请重试。"
                        )
                    else:
                        try:
                            mat_found = await _check_knowledge_versions(
                                workspace_id, req_docs_any, since
                            )
                        except Exception as error:
                            logger.warning(
                                "dalton_check_done material knowledge version query failed",
                                error=str(error),
                            )
                            missing.append(
                                "知识层版本无法核对（数据库查询失败），请重试；"
                                f"待核对：{'、'.join(req_docs_any)}。"
                            )
                        else:
                            if not any(mat_found[doc] for doc in req_docs_any):
                                missing.append(
                                    f"本轮 verdict 显示存在实质变化，但知识层 {'、'.join(req_docs_any)} "
                                    f"自 {since_label} 起均无 `source=tool` 新版本（至少需要其一）；"
                                    "下一步：用 `knowledge_update` 写入受影响文档。"
                                )

    # DALTON-HOOK(payoff-assessment): stock-move / thesis-delta declare this
    # key. The verdict table is append-only, so the check reads only the
    # LATEST verdict this run wrote into this workspace through this skill's
    # triggers (verdict_rows is already workspace- and kind/trigger-scoped;
    # with a conversation run named, only rows carrying that run_id count —
    # same strict attribution as the other run-scoped verdict checks). The
    # remedy for a missing field is to APPEND one verdict that carries it;
    # legacy rows without it can never block a later run.
    if closing.get("verdict_payoff_required") and verdict_rows:
        candidates = verdict_rows
        if conversation_run_id:
            candidates = [
                row
                for row in verdict_rows
                if str(row.get("run_id") or "") == str(conversation_run_id)
            ]
        latest = candidates[0] if candidates else None  # list_verdicts: newest first
        if latest is not None and _row_payoff_assessment(latest) is None:
            missing.append(
                f"本轮最新一条 `verdict`（{latest.get('verdict_id') or '?'}）缺少 `payoff_assessment`"
                "（`dalton-stock-move` / `dalton-thesis-delta` 必填）；"
                "下一步：调用 `knowledge_append_verdict` **再追加一条**带 `payoff_assessment` 的同内容 `verdict` 即可"
                "（`verdict` 表只追加、不能改写，本契约只看最新一条，旧记录不用管）——"
                '赔率没变填 `{"changed": false, "reason": "none"}`；'
                '赔率变了填 `{"changed": true, "reason": "<枚举值>"}`，`reason` 从 '
                '`"price_crossed_band"`（单纯股价越过三情景或买点价带）、'
                '`"scenario_revised"`（重算了三情景 EPS 或估值倍数假设）、'
                '`"expectations_migrated"`（Street consensus 或买方 bogey 明显移动）、'
                '`"catalyst_expired"`（催化剂已兑现或过期）、'
                '`"protection_failed"`（下行保护失效）中按主因选一个。'
            )

    gate = closing.get("gated_draft")
    if gate:
        gate_missing, gate_warnings = await _check_gated_draft(
            backend,
            gate,
            params,
            workspace_id,
            since,
            thread_id=thread_id,
            conversation_run_id=conversation_run_id,
            resolved=resolved_map,
        )
        missing.extend(gate_missing)
        warnings.extend(gate_warnings)

    publication = closing.get("published_or_awaiting_pm")
    if publication:
        missing.extend(
            await _check_published_or_awaiting(
                backend,
                publication,
                params,
                workspace_id,
                user_id,
                resolved=resolved_map,
            )
        )

    rule = closing.get("check_draft")
    if rule:
        draft_template = render_template(
            rule.get("draft") or contract.get("draft", ""), params
        )
        draft = resolved_map.get(draft_template, draft_template)
        required = rule.get("required", True)
        message = await _check_draft_sidecar(backend, draft)
        if message:
            # SKILL-optional check_draft: every failure mode stays a warning.
            (missing if required else warnings).append(message)

    lang_rule = closing.get("language_review")
    if lang_rule:
        required = lang_rule.get("required", True)
        gaps = await _check_language_review(
            backend,
            lang_rule,
            params,
            contract,
            run_id,
            thread_id,
            conversation_run_id,
            resolved=resolved_map,
            run_ctx=run_ctx,
        )
        for gap in gaps:
            (missing if required else warnings).append(gap)

    push_rule = closing.get("push_draft")
    if push_rule:
        missing.extend(
            await _check_push_draft(
                backend,
                push_rule,
                params,
                contract,
                run_id,
                thread_id,
                conversation_run_id=conversation_run_id,
                workspace_id=workspace_id,
                closing_trigger_kinds=triggers,
                resolved=resolved_map,
                run_ctx=run_ctx,
            )
        )

    mirror_rule = closing.get("earnings_calendar_mirror")
    if mirror_rule:
        missing.extend(
            await _check_earnings_calendar_mirror(
                backend, mirror_rule, params, user_id, since, since_label
            )
        )

    signal_rule = closing.get("calendar_wake_signal")
    if signal_rule:
        missing.extend(await _check_calendar_wake_signal(signal_rule, user_id))
    return missing, warnings, since_label


async def _locate_run_journals(
    backend: Any,
    workflow: str,
    run_id: str | None,
    thread_id: str | None,
    *,
    allow_terminated_manual: bool = False,
    run_ctx: _VerifiedRunContext | None = None,
) -> list[str] | None:
    """This workflow's run journal files; ``None`` when no same-name run
    exists (the manual path). An explicit ``run_id`` MUST locate this thread's
    completed run directory and its journals — never silently returning empty
    to fall back to the manual window. Raises ``_CannotVerify`` when a located
    or explicitly named run cannot be verified."""
    if not run_id and not thread_id:
        return None
    eff_allow_term = (
        run_ctx.allow_terminated_manual if run_ctx is not None else allow_terminated_manual
    )
    if isinstance(run_id, str) and run_id.strip():
        rid = run_id.strip()
        if run_ctx is not None and run_ctx.run_id == rid:
            if run_ctx.run_dir_error or run_ctx.run_dir is None:
                raise _CannotVerify(
                    run_ctx.run_dir_error or f"找不到指定 run_id（{rid}）的运行目录"
                )
            run_dir = run_ctx.run_dir
        else:
            run_dir, err = await _verify_explicit_run_dir(
                backend,
                workflow,
                rid,
                thread_id,
                allow_terminated_manual=eff_allow_term,
            )
            if err or run_dir is None:
                raise _CannotVerify(err or f"找不到指定 run_id（{run_id}）的运行目录")
        journals = await _glob(backend, f"{run_dir}/journal/*.json")
        if journals is None:
            raise _CannotVerify("无法扫描本次 run 的运行日志（journal）")
        if not journals:
            if eff_allow_term:
                return []
            raise _CannotVerify(
                f"指定 run_id（{rid}）的运行目录（{run_dir}）缺少运行日志（journal），不得退回手动窗口"
            )
        return journals
    run_dir = await _latest_run_dir(backend, workflow, thread_id)
    if run_dir is None:
        # No finished run of THIS workflow: manual semantics, whatever other
        # (possibly crashed) run directories sit on the thread.
        return None
    journals = await _glob(backend, f"{run_dir}/journal/*.json")
    if journals is None:
        raise _CannotVerify("无法扫描运行日志（journal）")
    return journals


async def _collect_run_dispatch_files(
    backend: Any,
    workflow: str,
    run_id: str | None,
    thread_id: str | None,
    *,
    allow_terminated_manual: bool = False,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[list[str] | None, float | None]:
    """(files, run_start): every file path this run's dispatches reported
    writing, as the dispatches themselves spelled them (``files`` entries; the
    evidence child's ``path|sha256`` strings included), plus the run's start
    (the earliest journal ``recorded_at``). ``(None, None)`` when this
    workflow has no run on the thread — the manual path."""
    journals = await _locate_run_journals(
        backend,
        workflow,
        run_id,
        thread_id,
        allow_terminated_manual=allow_terminated_manual,
        run_ctx=run_ctx,
    )
    if not journals:
        return None, None

    files: set[str] = set()
    started: float | None = None
    for path in journals:
        status, text = await _read_text_diagnosed(backend, path)
        if status == "error":
            raise _CannotVerify(f"运行日志读取失败（{path}），请重试")
        if status == "missing" or text is None:
            raise _CannotVerify(f"运行日志消失（{path}），请重试")
        try:
            doc = json.loads(text)
        except ValueError:
            raise _CannotVerify(f"运行日志不可解析（{path}），请重试")
        if not isinstance(doc, dict):
            raise _CannotVerify(f"运行日志结构异常（{path}），请重试")
        for entry in doc.get("dispatches") or []:
            if not isinstance(entry, dict):
                continue
            stamp = entry.get("recorded_at")
            if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                started = stamp if started is None else min(started, float(stamp))
            result = entry.get("result")
            if not isinstance(result, dict):
                continue
            for item in result.get("files") or []:
                if isinstance(item, str) and item.strip():
                    files.add(item.split("|", 1)[0].strip())

    # If this run was resumed from an earlier run (which may have paused for
    # main-agent knowledge writes before resuming), walk ``{run}/resume.json``
    # backward (up to 20 hops, with cycle detection) so ``started`` reflects
    # the earliest dispatch across the resume chain.
    cur_run_dir = posixpath.dirname(posixpath.dirname(journals[0]))
    visited_dirs = {cur_run_dir}
    for _ in range(20):
        resume_raw = await _read_text(backend, f"{cur_run_dir}/resume.json")
        if not resume_raw:
            break
        try:
            resume_doc = json.loads(resume_raw)
        except ValueError:
            break
        prior_dir = (
            resume_doc.get("resumed_from") if isinstance(resume_doc, dict) else None
        )
        if not isinstance(prior_dir, str) or not prior_dir.strip():
            break
        prior_dir = prior_dir.strip().rstrip("/")
        if prior_dir in visited_dirs:
            break
        visited_dirs.add(prior_dir)
        prior_journals = await _glob(backend, f"{prior_dir}/journal/*.json")
        for prior_path in prior_journals or []:
            prior_text = await _read_text(backend, prior_path)
            if not prior_text:
                continue
            try:
                prior_doc = json.loads(prior_text)
            except ValueError:
                continue
            if not isinstance(prior_doc, dict):
                continue
            for entry in prior_doc.get("dispatches") or []:
                if not isinstance(entry, dict):
                    continue
                stamp = entry.get("recorded_at")
                if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                    started = stamp if started is None else min(started, float(stamp))
        cur_run_dir = prior_dir
    return sorted(files), started


async def _run_start_epoch(run_id: str | None) -> int | None:
    """The run's ``created_at`` as epoch seconds from ``conversation_responses``;
    None when it cannot be read (no id, or the database is out of reach in this
    context)."""
    if not run_id:
        return None
    try:
        async with get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT EXTRACT(EPOCH FROM created_at)::bigint "
                    "FROM conversation_responses WHERE conversation_response_id = %s",
                    (run_id,),
                )
                row = await cur.fetchone()
    except Exception as error:
        logger.warning(
            "dalton_check_done run start query failed", error=str(error)
        )
        return None
    if not row or isinstance(row[0], bool) or not isinstance(row[0], (int, float)):
        return None
    return int(row[0])


async def _thread_start_epoch(thread_id: str | None) -> int | None:
    """The thread's ``created_at`` as epoch seconds; None when it cannot be
    read (no id, or the database is out of reach in this context)."""
    if not thread_id:
        return None
    try:
        async with get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT EXTRACT(EPOCH FROM created_at)::bigint "
                    "FROM conversation_threads WHERE conversation_thread_id = %s",
                    (thread_id,),
                )
                row = await cur.fetchone()
    except Exception as error:
        logger.warning(
            "dalton_check_done thread start query failed", error=str(error)
        )
        return None
    if not row or isinstance(row[0], bool) or not isinstance(row[0], (int, float)):
        # Anything but a real epoch (a stub cursor's mock, a NULL) reads as
        # "thread start unknown": the manual window then falls back to 24h,
        # the push-draft check fails closed.
        return None
    return int(row[0])


async def _push_draft_since_epoch(
    conversation_run_id: str | None,
    thread_id: str | None,
) -> int | None:
    """Start epoch of the current conversation turn for push-draft freshness:
    1. ``_run_start_epoch(conversation_run_id)`` from ``conversation_responses``,
    2. ``_thread_start_epoch(thread_id)`` from ``conversation_threads``.
    Never consults workflow journals or ``as_of`` midnight; returns ``None``
    when neither can be read so the caller fails closed."""
    started = await _run_start_epoch(conversation_run_id)
    if started is not None:
        return started
    return await _thread_start_epoch(thread_id)


async def _manual_since_epoch(
    params: dict[str, Any],
    thread_id: str | None,
    conversation_run_id: str | None = None,
) -> int:
    """The manual path's window start: THIS turn's start (the run's
    ``created_at``) first, because an auto-wake fired before an Eastern
    midnight crossing would otherwise anchor the window after everything the
    turn wrote; then the run's ``as_of`` day at midnight America/New_York
    (release_date/end are the aliases the contracts render); then the thread's
    start; and only when even that is unreadable, the last 24 hours — a window
    ending at today's midnight would drop notes written before a midnight
    crossing.

    A turn that is NAMED (``conversation_run_id``) but whose start cannot be
    read raises ``_RunStartUnavailable`` instead of falling back: every
    fallback window is a guess the workspace's older files could satisfy."""
    run_start = await _run_start_epoch(conversation_run_id)
    if run_start is not None:
        return run_start
    if conversation_run_id:
        raise _RunStartUnavailable(
            f"本轮运行（{conversation_run_id}）的开始时间未能读取"
        )
    day = str(
        params.get("as_of") or params.get("release_date") or params.get("end") or ""
    ).strip()
    if day and day != "latest":
        base = _day_start_eastern(day)
        if base is not None:
            return int(base.timestamp())
    thread_start = await _thread_start_epoch(thread_id)
    if thread_start is not None:
        return thread_start
    return int(time.time()) - 24 * 3600


async def _manual_window_or_gap(
    params: dict[str, Any],
    thread_id: str | None,
    conversation_run_id: str | None,
) -> tuple[int, list[str] | None]:
    """``(epoch, None)`` from the manual window, or ``(epoch, gap)`` when the
    turn is named but its start is unreadable — the 24h floor keeps the
    remaining checks running while the gap forces ``done=false``."""
    try:
        return await _manual_since_epoch(params, thread_id, conversation_run_id), None
    except _RunStartUnavailable:
        return int(time.time()) - 24 * 3600, [_RUN_START_UNAVAILABLE_MESSAGE]


_SCAN_RC_RE = re.compile(r"^__DALTON_SCAN_RC__=(\d+)\s*$")


async def _scan_reviewable_since(backend: Any, since_epoch: int) -> list[str] | None:
    """Reviewable ``.md`` files under the existing scan roots modified at/after
    ``since_epoch`` — mtime via the same ``stat -c %Y`` the ``modified_on``
    checks use. ``None`` when the scan cannot run (fail-closed at the caller):
    a dead executor or failed ``cd`` prints no rc marker, and a nonzero find
    exit (say an unreadable directory) is a failed scan, not an empty one.
    A root that does not exist is simply not scanned. A candidate whose mtime
    cannot be read stays IN the list: the file sits under a reviewable root,
    and unprovable age must not read as out-of-window."""
    roots = []
    for root in _REVIEWABLE_ROOTS:
        # The probe answers one of two markers whenever the shell ran — a dead
        # executor (or failed cd) prints neither, and that is a failed scan,
        # not a missing root.
        probe = await _run_command(
            backend,
            f"{{ test -d {root} && echo __DALTON_DIR_{root} "
            f"|| echo __DALTON_DIR_NONE; }}",
        )
        if probe is None:
            return None
        if f"__DALTON_DIR_{root}" in probe[1]:
            roots.append(root)
        elif "__DALTON_DIR_NONE" not in probe[1]:
            return None
    if not roots:
        return []
    listing = await _run_command(
        backend,
        f"{{ find {' '.join(roots)} -type f -name '*.md' 2>/dev/null; "
        f'echo "__DALTON_SCAN_RC__=$?"; }}',
    )
    if listing is None:
        return None
    output = listing[1]
    rc: int | None = None
    path_lines: list[str] = []
    for line in output.splitlines():
        match = _SCAN_RC_RE.match(line.strip())
        if match:
            rc = int(match.group(1))
            continue
        if line.strip():
            path_lines.append(line.strip())
    if rc != 0:
        # find itself failed (unreadable directory, sandbox error): the
        # listing is not trustworthy either way.
        return None
    kept: list[str] = []
    for path in path_lines:
        stat = await _run_command(backend, f"stat -c %Y {shlex.quote(path)}")
        if stat is not None and stat[0] == 0:
            try:
                mtime = int(stat[1].strip().splitlines()[-1])
            except (ValueError, IndexError):
                mtime = None
            if mtime is not None and mtime < since_epoch:
                continue
        kept.append(path)
    return kept


async def _last_review_pass_sha256(
    backend: Any,
    workflow: str,
    run_id: str | None,
    thread_id: str | None,
    *,
    allow_terminated_manual: bool = False,
    run_ctx: _VerifiedRunContext | None = None,
) -> tuple[bool, str | None]:
    """(found_run, sha): whether a same-name run exists, and its last PASSING
    review record's ``draft_sha256`` (None when the run has no pass record).
    Reads the located journals directly — never ``_collect_review_records``,
    whose unfinished-run refusal would let a neighbour workflow's crashed run
    fail this lookup. Raises ``_CannotVerify`` when a located run cannot be
    scanned."""
    journals = await _locate_run_journals(
        backend,
        workflow,
        run_id,
        thread_id,
        allow_terminated_manual=allow_terminated_manual,
        run_ctx=run_ctx,
    )
    if journals is None:
        return False, None
    for entry in reversed(await _review_records_from_journals(backend, journals)):
        if entry.get("status") != "ok":
            continue
        result = entry.get("result")
        # The shared reviewer contract (round 3 #6): an invalid reply (missing
        # items, stringly check numbers) or a pass carrying must_fix (that is a
        # revise) is not a passing review — keep looking for a real one.
        if reviewer_reply_error(result) is not None:
            continue
        if effective_review_verdict(result) != "pass":
            continue
        # Caller-bound hash on the journal record (the driver hashed the draft
        # named by the dispatch's reviewDraft opt) — never the result's echo.
        sha = entry.get("draft_sha256")
        return True, sha if isinstance(sha, str) and _SHA256_RE.match(sha) else None
    return True, None


async def _check_language_record(
    backend: Any,
    path: str,
    *,
    accept_review_sha: bool,
    workflow: str,
    run_id: str | None,
    thread_id: str | None,
    allow_terminated_manual: bool = False,
    run_ctx: _VerifiedRunContext | None = None,
) -> str:
    """``''`` when ``path``'s ``<path>.language.json`` carries rounds 1 and 2
    with the LAST round-2 hash equal to the CURRENT file's hash (or, when
    ``accept_review_sha``, the last passing review's hash); else the gap."""
    json_path = f"{path}.language.json"
    status, text = await _read_text_diagnosed(backend, json_path)
    if status == "error":
        return f"语言审查记录读取出错（{json_path}），无法核对，请重试。"
    if status == "missing" or text is None:
        return (
            f"缺少语言审查记录 {json_path}；下一步：对 {path} 调用 "
            "check_language(round=1) 并按清单修改，内容定稿后再调用 check_language(round=2)。"
        )
    try:
        doc = json.loads(text)
    except ValueError:
        return f"语言审查记录不可解析（{json_path}），请重跑 check_language。"
    rounds = doc.get("rounds") if isinstance(doc, dict) else None
    if not isinstance(rounds, list):
        return f"语言审查记录结构异常（{json_path}，缺 rounds 数组），请重跑 check_language。"
    round1 = next((r for r in rounds if isinstance(r, dict) and r.get("round") == 1), None)
    round2 = next(
        (r for r in reversed(rounds) if isinstance(r, dict) and r.get("round") == 2), None
    )
    if round1 is None or round2 is None:
        return (
            f"{path} 的语言审查记录 {json_path} 缺少第 {'1' if round1 is None else '2'} 轮；"
            "下一步：初稿阶段调用 check_language(round=1) 并按清单修改，"
            "内容定稿后调用 check_language(round=2)，改稿后再调用一次 round=2 复核。"
        )
    last2_sha = round2.get("draft_sha256")
    if not isinstance(last2_sha, str) or not _SHA256_RE.match(last2_sha):
        return (
            f"{path} 的语言审查第 2 轮记录里没有 64 位十六进制的草稿哈希（{json_path}），"
            "请重跑 check_language(round=2)。"
        )

    status, file_text = await _read_text_diagnosed(backend, path)
    if status != "ok" or file_text is None:
        return f"被审文件读取失败（{path}），无法核对语言审查哈希，请重试。"
    current = hashlib.sha256(file_text.encode("utf-8")).hexdigest()
    if last2_sha == current:
        return ""
    if accept_review_sha:
        try:
            found_run, review_sha = await _last_review_pass_sha256(
                backend,
                workflow,
                run_id,
                thread_id,
                allow_terminated_manual=allow_terminated_manual,
                run_ctx=run_ctx,
            )
        except _CannotVerify as error:
            return (
                f"{path} 的第 2 轮语言审查针对的可能不是终稿（记录哈希 {last2_sha[:12]}…，"
                f"当前哈希 {current[:12]}…），且审稿哈希无法核对（{error}），请重试。"
            )
        if not found_run:
            # A manual close (no same-name run): there is no review journal to
            # reconcile against, so the only reading is that the draft changed
            # after round 2 — the fix is another round 2, not a run_id hunt.
            return (
                f"{path} 的终稿在第 2 轮语言审查后被改过：{json_path} 最后一条第 2 轮记录哈希 "
                f"{last2_sha[:12]}…，当前哈希 {current[:12]}…；"
                "请对当前稿再跑 check_language(round=2)。"
            )
        if review_sha is not None and last2_sha == review_sha:
            return ""
    return (
        f"第 2 轮语言审查针对的是旧草稿：{json_path} 最后一条第 2 轮记录哈希 "
        f"{last2_sha[:12]}…，当前 {path} 哈希 {current[:12]}…；"
        "下一步：对终稿再调用一次 check_language(round=2) 复核后再送审。"
    )


async def _contract_declared_paths(
    backend: Any,
    contract: dict[str, Any],
    params: dict[str, Any],
    resolved: dict[str, str] | None = None,
) -> list[str]:
    """Concrete paths the contract's stage artifacts declare (each with its
    ``fresh_this_run`` flag), expanded the way ``_check_artifact`` gates them
    (requires_param, requires_json, derive, glob). A declared note joins the
    language-review targets regardless of mtime unless it is fresh_this_run —
    a reused note owes its records too (the same-hash two-round pass satisfies
    it; no re-review is demanded), while a fresh one must be this run's
    writing."""
    resolved_map = resolved or {}
    workspace_dir = getattr(backend, "workspace_dir", None)
    if not isinstance(workspace_dir, str):
        workspace_dir = None
    paths: list[tuple[str, bool]] = []
    for stage in contract.get("stages") or []:
        if stage.get("requires_param") and not params.get(stage["requires_param"]):
            continue
        for artifact in stage.get("artifacts") or []:
            if artifact.get("requires_param") and not params.get(
                artifact["requires_param"]
            ):
                continue
            condition = artifact.get("requires_json")
            if condition:
                state_path = render_template(condition["json"], params)
                status, state_text = await _read_text_diagnosed(backend, state_path)
                met = False
                if status == "ok" and state_text is not None:
                    try:
                        state = json.loads(state_text)
                    except ValueError:
                        state = None
                    value = state.get(condition["field"]) if isinstance(state, dict) else None
                    met = isinstance(value, str) and value == condition["equals"]
                if not met:
                    # The artifact check itself reports unreadable conditions;
                    # for target collection, not-met (or unreadable) is a skip.
                    continue
            if artifact.get("derive"):
                derive = artifact["derive"]
                doc_path = render_template(derive["json"], params)
                status, text = await _read_text_diagnosed(backend, doc_path)
                items = None
                if status == "ok" and text is not None:
                    try:
                        doc = json.loads(text)
                    except ValueError:
                        doc = None
                    items = doc.get(derive["pointer"]) if isinstance(doc, dict) else None
                for item in items or []:
                    value = item.get(derive["field"]) if isinstance(item, dict) else None
                    if value is not None:
                        paths.append(
                            (
                                render_template(
                                    artifact["path"],
                                    {**params, derive["field"]: str(value)},
                                ),
                                False,
                            )
                        )
                continue
            template = render_template(artifact["path"], params)
            explicit_key = artifact.get("path_param")
            explicit = (
                str(params.get(explicit_key) or "").strip() if explicit_key else ""
            )
            if explicit:
                explicit_path = render_template(explicit, params)
                explicit_gap, _note, checked_path = await _validate_explicit_artifact_path(
                    explicit_path, template, backend
                )
                if explicit_gap is not None:
                    # Shape-invalid explicit path: the artifact check reports
                    # it; it is nobody's language target.
                    continue
                concrete_path = checked_path or explicit_path
            else:
                concrete_path = resolved_map.get(template, template)
            if artifact.get("glob"):
                matches = await _glob(backend, concrete_path)
                paths.extend(
                    (m, False)
                    for m in (matches or [])
                    if not m.endswith(SIDECAR_SUFFIXES)
                )
            else:
                paths.append(
                    (
                        resolved_map.get(template, concrete_path),
                        bool(artifact.get("fresh_this_run")),
                    )
                )
    return [
        (rel, fresh)
        for rel, fresh in (
            (_workspace_relative(p, workspace_dir), fresh) for p, fresh in paths
        )
        if is_reviewable_deliverable(rel, workspace_dir)
    ]


async def _check_language_review(
    backend: Any,
    rule: dict[str, Any],
    params: dict[str, Any],
    contract: dict[str, Any],
    run_id: str | None,
    thread_id: str | None,
    conversation_run_id: str | None = None,
    *,
    resolved: dict[str, str] | None = None,
    run_ctx: _VerifiedRunContext | None = None,
) -> list[str]:
    """Every formal deliverable this run wrote owes two language-review rounds:
    the contract's declared draft and notes — ``fresh_this_run`` ones only
    when this run wrote them (a reused draft, e.g. dalton-publish's approved
    original, rides its existing same-hash records) — plus each reviewable
    file the run's dispatches reported, plus what the mtime window scan of the
    workspace finds (the dispatch list is not a complete write ledger — the
    main agent's own writes never go through a dispatch). Fail-closed
    throughout. ``published/`` archives are nobody's language target (see
    is_reviewable_deliverable): their review is the draft's."""
    resolved_map = resolved or {}
    draft_template = render_template(rule["draft"], params)
    draft = resolved_map.get(draft_template, draft_template)
    # An autospec'd backend answers `workspace_dir` with a Mock — only a real
    # string root can anchor an absolute spelling of a file.
    workspace_dir = getattr(backend, "workspace_dir", None)
    if not isinstance(workspace_dir, str):
        workspace_dir = None

    draft_rel = _workspace_relative(draft, workspace_dir)
    targets: list[str] = [draft]
    seen = {draft_rel}

    def _add(path: str) -> None:
        rel = _workspace_relative(path, workspace_dir)
        if rel in seen or not is_reviewable_deliverable(path, workspace_dir):
            return
        seen.add(rel)
        targets.append(rel)

    # 0. The run's window first — every target below must be this run's
    # writing, a reused note's old records included.
    allow_term = (
        run_ctx.allow_terminated_manual
        if run_ctx is not None
        else _allow_terminated_manual(contract["name"], params, run_id)
    )
    try:
        run_files, run_start = await _collect_run_dispatch_files(
            backend,
            contract["name"],
            run_id,
            thread_id,
            allow_terminated_manual=allow_term,
            run_ctx=run_ctx,
        )
    except _CannotVerify as error:
        return [f"本次运行写入的正式产物无法核对（{error}），请重试。"]
    if run_start is not None:
        since_epoch = int(run_start)
    else:
        since_epoch, gap = await _manual_window_or_gap(
            params, thread_id, conversation_run_id
        )
        if gap:
            return gap

    gates = (contract.get("closing") or {}).get("gated_draft")
    if gates:
        # 分支选择跟随本轮的门禁结果（round 3 #1）：本轮 passed=false 的门禁
        # 分支由 gated_draft 自己判定（语言审查随之不要求，遗留草稿也不审）；
        # 门禁读取的 gap 同样交给 gated_draft 汇报，这里不重复报。
        gates_outcome, gates_gaps = await _gates_outcome_this_run(
            backend,
            gates,
            params,
            resolved_map,
            datetime.fromtimestamp(since_epoch, tz=timezone.utc),
        )
        if gates_gaps or gates_outcome == "failed":
            return []
        # A gated contract legitimately has no draft when the gate failed; a
        # missing draft is the gate branch's own gap to report.
        status, _ = await _read_text_diagnosed(backend, draft)
        if status == "missing":
            return []

    # 1. What the contract declares — only ``fresh_this_run`` files must be
    # this run's writing; a reused draft (dalton-publish's approved original,
    # a resume carry-over) stays a language target on its existing same-hash
    # records. A declared path whose file is affirmatively absent is skipped —
    # the artifact check reports the missing file itself.
    for declared, fresh_path in await _contract_declared_paths(
        backend, contract, params, resolved=resolved_map
    ):
        status, _ = await _read_text_diagnosed(backend, declared)
        if status == "missing":
            continue
        if fresh_path:
            info = await _file_info(backend, declared)
            if (
                info.mtime_epoch is not None
                and info.mtime_epoch < since_epoch - MTIME_TOLERANCE_SECONDS
            ):
                continue
        _add(declared)

    # 2. What the dispatches reported writing.
    for path in run_files or []:
        _add(path)

    # 3. The deterministic mtime manifest: dispatch reports can miss files (a
    # manual flow, a subagent that never echoed a path — and the MAIN agent's
    # own writes, which never go through a dispatch), so the workspace itself
    # is scanned for reviewable files written inside the run's window — the
    # run's start when there is one, else the manual window. A scan that
    # cannot run is a gap, never a pass. (The dispatch ledger is NOT a write
    # ledger: audit r1 #5 — a main-agent note outside the contract would
    # otherwise skip review; reviewing a neighbour flow's in-window file is
    # extra cost, not an error. Machine collection packets are kept out by
    # is_reviewable_deliverable, not by this scan.)
    scanned = await _scan_reviewable_since(backend, since_epoch)
    if scanned is None:
        return ["无法扫描工作区的正式产物（find/stat），无法核对，请重试。"]
    for path in scanned:
        _add(path)

    gaps: list[str] = []
    for target in targets:
        gap = await _check_language_record(
            backend,
            target,
            accept_review_sha=_workspace_relative(target, workspace_dir) == draft_rel,
            workflow=contract["name"],
            run_id=run_id,
            thread_id=thread_id,
            allow_terminated_manual=allow_term,
            run_ctx=run_ctx,
        )
        if gap:
            gaps.append(gap)
    return gaps


# The push-draft freshness check shares the module's one tolerance (see
# MTIME_TOLERANCE_SECONDS at the top); the alias keeps its call sites reading.
_PUSH_DRAFT_MTIME_TOLERANCE_SECONDS = MTIME_TOLERANCE_SECONDS


# DALTON-HOOK(payoff-assessment): the push-draft skip keys off this run's
# verdict, which since the payoff field also carries whether the odds moved.
async def _current_run_push_skip_state(
    conversation_run_id: str | None,
    workspace_id: str | None = None,
    trigger_kinds: list[str] | None = None,
) -> tuple[bool, str | None]:
    """``(skip_push_draft, payoff_reason_zh)`` for the current conversation run.

    Skip stays reserved for a ``NO_CHANGE`` verdict whose odds did NOT move
    (``payoff_assessment`` absent-but-legacy, or ``changed`` false). A
    ``NO_CHANGE`` with ``payoff_assessment.changed=true`` owes the PM a push,
    so it returns ``(False, reason_zh)`` and the push-draft rule keeps holding;
    rows without a ``run_id`` match never qualify (same attribution as
    ``get_verdict_for_execution``). ``workspace_id`` pins the lookup to this
    workspace and ``trigger_kinds`` to the contract's declared triggers (for
    stock-move: ``price_move``) — the same scope the closing verdict checks
    use, so a verdict this run wrote to another workspace or under another
    trigger cannot flip this one's gates."""
    try:
        from src.dalton.database.verdicts import get_verdict_for_execution
        from src.dalton.knowledge.render import PAYOFF_REASON_ZH

        row = await get_verdict_for_execution(
            run_id=conversation_run_id,
            workspace_id=(workspace_id or "").strip() or None,
            trigger_kind=(trigger_kinds or [None])[0],
        )
    except Exception as error:
        logger.warning(
            "dalton_check_done execution verdict query failed", error=str(error)
        )
        return (False, None)
    if not isinstance(row, dict) or row.get("word") != "NO_CHANGE":
        return (False, None)
    payload = row.get("payload")
    payoff = (
        payload.get("payoff_assessment") if isinstance(payload, dict) else None
    )
    if isinstance(payoff, dict) and payoff.get("changed") is True:
        reason = str(payoff.get("reason") or "")
        return (False, PAYOFF_REASON_ZH.get(reason) or "赔率发生变化")
    return (True, None)


async def _check_push_draft(
    backend: Any,
    rule: dict[str, Any],
    params: dict[str, Any],
    contract: dict[str, Any],
    run_id: str | None,
    thread_id: str | None,
    *,
    conversation_run_id: str | None = None,
    workspace_id: str | None = None,
    closing_trigger_kinds: list[str] | None = None,
    resolved: dict[str, str] | None = None,
    run_ctx: _VerifiedRunContext | None = None,
) -> list[str]:
    """Check ``closing.push_draft``: file existence, written in the current
    round (mtime >= run/thread start epoch - 5s tolerance, fail-closed when
    unreadable), and two-round language review matching current file sha256.

    ``closing_trigger_kinds`` is the contract's ``verdict_trigger`` list: the
    skip lookup stays scoped to those triggers, same as the closing checks."""
    path_template = render_template(rule["path"], params)
    path = (resolved or {}).get(path_template, path_template)
    skip_no_change = False
    payoff_reason: str | None = None
    if rule.get("skip_when_no_change"):
        skip_no_change, payoff_reason = await _current_run_push_skip_state(
            conversation_run_id,
            workspace_id,
            trigger_kinds=_as_trigger_list(closing_trigger_kinds),
        )
    # A NO_CHANGE whose odds moved still owes a push draft; the gap message
    # says why, or the model reads the requirement as a filter bug.
    payoff_note = (
        f"——本轮 `verdict` 为 `NO_CHANGE` 但 `payoff_assessment.changed=true`（{payoff_reason}），"
        "维持原看法但盈亏比或保护条件变化仍须写推送稿（`## 结论` 首句按 `dalton-conventions` §8 写明「维持原看法」及具体变化原因，不加原文没有的操作建议）并完成两轮语言审查"
        if payoff_reason
        else ""
    )
    status, _ = await _read_text_diagnosed(backend, path)
    if status == "error":
        return [f"推送稿读取出错（{path}），无法核对，请重试。"]
    if status == "missing":
        if skip_no_change:
            return []
        return [
            f"缺少推送稿 {path}（文件不存在{payoff_note}）；"
            f"下一步：写入本轮推送稿 {path}，调用 `check_language(round=1)` 并按清单修改，"
            "内容定稿后再调用 `check_language(round=2)`。"
        ]

    allow_term = (
        run_ctx.allow_terminated_manual
        if run_ctx is not None
        else _allow_terminated_manual(contract["name"], params, run_id)
    )
    if contract["name"] == "earnings-deep-update" and allow_term:
        try:
            _run_files, run_start = await _collect_run_dispatch_files(
                backend,
                contract["name"],
                run_id,
                thread_id,
                allow_terminated_manual=True,
                run_ctx=run_ctx,
            )
        except _CannotVerify as error:
            return [
                f"无法读取已核实运行（{run_id}）的时间窗口（{error}），"
                f"无法核对推送稿 {path} 是否为本次运行写入，请重试。"
            ]
        if run_start is not None:
            since_epoch: int | None = int(run_start)
        else:
            since_epoch = await _push_draft_since_epoch(conversation_run_id, thread_id)
    else:
        since_epoch = await _push_draft_since_epoch(conversation_run_id, thread_id)
    if since_epoch is None:
        return [
            f"无法读取本轮运行开始时间（run_id 与 thread_id 均未读到开始时间），"
            f"无法核对推送稿 {path} 是否为本轮写入，请重试。"
        ]

    info = await _file_info(backend, path)
    if info.mtime_epoch is None:
        return [f"无法读取推送稿修改时间（{path}），无法核对是否为本轮写入，请重试。"]
    if info.mtime_epoch < since_epoch - _PUSH_DRAFT_MTIME_TOLERANCE_SECONDS:
        if skip_no_change:
            return []
        return [
            f"推送稿 {path} 修改时间（{info.mtime_epoch}）早于本轮运行开始时间（{since_epoch}），"
            f"非本轮新写{payoff_note}；下一步：用本轮内容重写 {path}，并重新完成 `check_language(round=1)` 与 `check_language(round=2)`。"
        ]

    gap = await _check_language_record(
        backend,
        path,
        accept_review_sha=False,
        workflow=contract["name"],
        run_id=run_id,
        thread_id=thread_id,
        allow_terminated_manual=allow_term,
        run_ctx=run_ctx,
    )
    return [gap] if gap else []


async def _check_draft_sidecar(backend: Any, draft: str) -> str:
    """"" when ``draft``'s check_draft sidecar records the CURRENT draft's
    hash, else the gap."""
    draft_text = await _read_text(backend, draft)
    audit_text = await _read_text(backend, _sidecar_path(draft))
    if draft_text is None:
        return f"check_draft 目标草稿不存在：{draft}。"
    if audit_text is None:
        return (
            f"缺少数字核验侧车 {_sidecar_path(draft)}；"
            f"下一步：对 {draft} 调用 check_draft。"
        )
    match = _DRAFT_HASH_RE.search(audit_text)
    if match is None:
        return (
            f"{_sidecar_path(draft)} 里读不到草稿哈希；"
            f"重新调用 check_draft(draft_path='{draft}')。"
        )
    current = hashlib.sha256(draft_text.encode("utf-8")).hexdigest()
    if not current.startswith(match.group(1)):
        return (
            f"check_draft 核验的是旧草稿：侧车 {_sidecar_path(draft)} 记录哈希 "
            f"{match.group(1)[:12]}…，当前 {draft} 的哈希 "
            f"{current[:12]}…。下一步：对最终稿重新调用 check_draft。"
        )
    return ""


async def _check_knowledge_unless_no_change(
    workspace_id: str | None,
    docs: list[str],
    verdict_rows: list[dict[str, Any]],
    since: datetime,
) -> list[str]:
    """A non-NO_CHANGE word among this round's verdicts pulls at least one
    knowledge update behind it. Any such row counts — the stricter reading
    when one day carries several rounds."""
    changed = sorted(
        {str(row.get("word")) for row in verdict_rows if row.get("word") != "NO_CHANGE"}
    )
    if not changed:
        return []
    if not workspace_id:
        return ["无 workspace_id，条件知识更新无法核对（需在公司工作区线程调用），请重试。"]
    try:
        found = await _check_knowledge_versions(workspace_id, docs, since)
    except Exception as error:
        logger.warning(
            "dalton_check_done conditional knowledge query failed", error=str(error)
        )
        return [
            (
                "条件知识更新无法核对（数据库查询失败），请重试；"
                f"待核对：{'、'.join(docs)}。"
            )
        ]
    if any(found.get(doc) for doc in docs):
        return []
    return [
        (
            f"本轮 verdict 为 {'/'.join(changed)}（非 NO_CHANGE），但知识层 {'、'.join(docs)} "
            f"自 {since.date().isoformat()} 起均无 source=tool 新版本（至少需要其一）；"
            "下一步：用 knowledge_update 写入受影响的文档。"
        )
    ]


def _gates_file_error(doc: Any) -> str | None:
    """The gate-result file's own contract: ``{"passed": false, "failed_gates":
    [{"gate": 1-6, "reason": "…"}], "as_of": "…"}`` with at least one failed
    gate that carries a reason (prompt review batch 1 round 2 #3)."""
    if not isinstance(doc, dict):
        return "门禁结果文件需为 JSON 对象"
    if doc.get("passed") is not False:
        return "passed 不是 false（门禁未过分支要求 passed=false 的门禁结果文件）"
    failed = doc.get("failed_gates")
    if not isinstance(failed, list) or not failed:
        return "failed_gates 缺失或为空（至少一条未通过的门禁）"
    for idx, item in enumerate(failed):
        if not isinstance(item, dict):
            return f"failed_gates[{idx}] 需为对象"
        gate = item.get("gate")
        if not isinstance(gate, int) or isinstance(gate, bool) or not 1 <= gate <= 6:
            return f"failed_gates[{idx}].gate 需为 1–6 的门禁编号"
        if not str(item.get("reason") or "").strip():
            return f"failed_gates[{idx}].reason 缺失（每条失败门禁都要有原因）"
    return None


async def _check_verdicts_this_run(
    workspace_id: str,
    *,
    kinds: list[str],
    since: datetime,
    thread_id: str | None,
    conversation_run_id: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    """This run's verdicts and whether they were attributed by ``run_id``.

    When the caller names this turn's conversation run, attribution is STRICT:
    only rows whose ``run_id`` equals it count — rows without a ``run_id``
    never stand in (prompt review batch 1 round 3 #2). Only when no
    conversation run was named does the ``since`` window stand, and the caller
    says so in a warning (without nudging the model toward any parameter: the
    conversation run id is not something the model passes).
    """
    rows = await _check_verdicts(
        workspace_id, kinds=kinds, since=since, thread_id=thread_id
    )
    if conversation_run_id:
        return (
            [
                row
                for row in rows
                if str(row.get("run_id") or "") == str(conversation_run_id)
            ],
            True,
        )
    return rows, False


_DOWNGRADED_ACTIONABILITY_VALUES = frozenset({"wait_price", "wait_evidence", "pass"})


async def _gates_outcome_and_doc_this_run(
    backend: Any,
    gate: dict[str, Any],
    params: dict[str, Any],
    resolved: dict[str, str] | None,
    since: datetime,
) -> tuple[str, list[str], dict[str, Any] | None]:
    """("failed" | "passed" | "absent", gaps, parsed_doc): THIS round's gate-result file.

    本轮的标准（round 3 #1）：文件 mtime 在本轮窗口内（MTIME_TOLERANCE_SECONDS）
    且 ``as_of`` 与参数一致；不满足任一就不是本轮的门禁结果（"absent"），读取
    或解析失败是 gap（fail-closed，绝不默默放过）。"""
    template = gate.get("gates_file")
    if not template:
        return "absent", [], None
    path = render_template(template, params)
    path = (resolved or {}).get(path, path)
    status, text = await _read_text_diagnosed(backend, path)
    if status == "error":
        return "absent", [f"门禁结果文件读取出错（{path}），无法判定门禁结果，请重试。"], None
    if status == "missing" or text is None:
        return "absent", [], None
    info = await _file_info(backend, path)
    if info.mtime_epoch is None:
        return "absent", [f"门禁结果文件 {path} 的修改时间无法读取，无法确认是本轮结果，请重试。"], None
    if info.mtime_epoch < int(since.timestamp()) - MTIME_TOLERANCE_SECONDS:
        return "absent", [], None
    try:
        doc = json.loads(text)
    except ValueError:
        return (
            "absent",
            [
                f"门禁结果文件不可解析（{path}），需要重写为合法 JSON：门禁未过写 "
                '{"passed": false, "failed_gates": [{"gate": 1, "reason": "…"}], "as_of": "YYYY-MM-DD"}'
                '（gate 取整数 1–6），门禁全过写 {"passed": true, "failed_gates": [], "as_of": "YYYY-MM-DD"}'
            ],
            None,
        )
    if not isinstance(doc, dict) or str(doc.get("as_of") or "") != str(
        params.get("as_of") or ""
    ):
        recorded_as_of = doc.get("as_of") if isinstance(doc, dict) else None
        return (
            "absent",
            [
                f"门禁结果文件 {path} 的 as_of（{recorded_as_of!r}）与参数 as_of 不一致，"
                "不能当作本轮结果；下一步：按本轮参数重写该文件。"
            ],
            None,
        )
    if doc.get("passed") is True:
        return "passed", [], doc
    gates_error = _gates_file_error(doc)
    if gates_error:
        return "absent", [f"门禁结果文件不合契约（{path}）：{gates_error}。"], None
    return "failed", [], doc


async def _gates_outcome_this_run(
    backend: Any,
    gate: dict[str, Any],
    params: dict[str, Any],
    resolved: dict[str, str] | None,
    since: datetime,
) -> tuple[str, list[str]]:
    """("failed" | "passed" | "absent", gaps): THIS round's gate-result file."""
    outcome, gaps, _ = await _gates_outcome_and_doc_this_run(
        backend, gate, params, resolved, since
    )
    return outcome, gaps


async def _is_v1_thesis_without_underwriting(workspace_id: str | None) -> bool:
    """True only when ``dalton_knowledge_versions`` holds a valid pure v1
    ``thesis`` (no file fallback; ``_resolve_schema_version`` must resolve to 1
    with no v2 fields)."""
    if not workspace_id:
        return False
    try:
        from src.dalton.database import knowledge as db_knowledge
        from src.dalton.knowledge.ops import _resolve_schema_version

        row = await db_knowledge.latest_valid_version(workspace_id, "thesis")
    except Exception:
        return False
    if not isinstance(row, dict):
        return False
    doc = row.get("content")
    if not isinstance(doc, dict) or not doc:
        return False
    if not isinstance(doc.get("house_view"), dict) or not doc.get("house_view"):
        return False
    if "underwriting" in doc and doc.get("underwriting") is not None:
        return False
    return _resolve_schema_version("thesis", doc) == 1


async def _check_gated_draft(
    backend: Any,
    gate: dict[str, Any],
    params: dict[str, Any],
    workspace_id: str | None,
    since: datetime,
    *,
    thread_id: str | None = None,
    conversation_run_id: str | None = None,
    resolved: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """The two gate branches, chosen by THIS round's gate-result file first
    (round 3 #1): a fresh ``passed=false`` file means the failure branch no
    matter what drafts are lying around; ``passed=true`` or no fresh file
    means the draft branch, which demands a draft written THIS round (mtime in
    the window). The failure branch owes this run's verdict — any of the five
    words, chosen by the argument's actual change — and a thesis update behind
    it (``knowledge_docs_any`` when thesis is v2, or
    ``knowledge_docs_any_unless_no_change`` when the word is not NO_CHANGE; an
    existing pure v1 thesis in DB without ``underwriting`` is not forced to
    upgrade to v2 when a gate fails and the verdict is NO_CHANGE, provided the
    gate-result file records ``actionability_after``). Neither signature readable
    is 无法判定, never a pass. Returns (missing, warnings)."""
    draft_template = render_template(gate["draft"], params)
    draft = (resolved or {}).get(draft_template, draft_template)

    outcome, gates_gaps, gates_doc = await _gates_outcome_and_doc_this_run(
        backend, gate, params, resolved, since
    )
    if gates_gaps:
        return gates_gaps, []

    if outcome == "failed":
        # The failure branch: the file already named its reasoned failed
        # gates; what it owes beyond them is this run's verdict (+ thesis).
        kinds = list(gate["absent_verdict_kinds_any"])
        if not workspace_id:
            return [
                (
                    f"本轮门禁结果为未通过（{draft} 不再要求），但无 workspace_id 无法核对"
                    "门禁未过分支的 verdict；请在公司工作区线程重试。"
                )
            ], []
        warnings: list[str] = []
        try:
            rows, by_run_id = await _check_verdicts_this_run(
                workspace_id,
                kinds=kinds,
                since=since,
                thread_id=thread_id,
                conversation_run_id=conversation_run_id,
            )
        except Exception as error:
            logger.warning("dalton_check_done gate verdict query failed", error=str(error))
            return [
                (
                    "本轮门禁结果为未通过，但门禁未过分支的 verdict 无法核对"
                    "（数据库查询失败），无法判定门禁结果，请重试。"
                )
            ], warnings
        if not by_run_id:
            warnings.append(
                "verdict 按时间窗口归因（未取到本轮对话的 run 标识，可能计入本窗口内"
                "其他轮次的 verdict）。"
            )
        if not rows:
            return [
                (
                    f"本轮门禁结果为未通过，但本轮没有五词结论（{'/'.join(f'`{k}`' for k in kinds)}）的 `verdict`"
                    "；下一步：按论点的实际变化调用 `knowledge_append_verdict` 写其中之一"
                    "（论点确实没有变化才写 `NO_CHANGE`）；已完成的赔率判断写在给投资经理的说明里。"
                )
            ], warnings
        missing: list[str] = []
        req_docs = list(gate.get("knowledge_docs_any") or [])
        if req_docs:
            try:
                found = await _check_knowledge_versions(workspace_id, req_docs, since)
            except Exception as error:
                logger.warning(
                    "dalton_check_done gate knowledge query failed", error=str(error)
                )
                missing.append(
                    (
                        "门禁未过分支的知识层更新无法核对（数据库查询失败），请重试；"
                        f"待核对：{'、'.join(req_docs)}。"
                    )
                )
                found = None
            if found is not None and not any(found.get(doc) for doc in req_docs):
                is_v1_no_change = (
                    req_docs == ["thesis"]
                    and all(str(row.get("word")) == "NO_CHANGE" for row in rows)
                    and await _is_v1_thesis_without_underwriting(workspace_id)
                )
                if is_v1_no_change:
                    act_after = (
                        gates_doc.get("actionability_after")
                        if isinstance(gates_doc, dict)
                        else None
                    )
                    if (
                        not isinstance(act_after, str)
                        or act_after not in _DOWNGRADED_ACTIONABILITY_VALUES
                    ):
                        gates_template = gate.get("gates_file") or ""
                        gates_path = render_template(gates_template, params)
                        gates_path = (resolved or {}).get(gates_path, gates_path)
                        missing.append(
                            (
                                f"本轮门禁结果为未通过且工作区 `thesis` 仍为第 1 版（`verdict=\"NO_CHANGE\"`），"
                                f"门禁结果文件（{gates_path}）缺少合法的降级行动建议 "
                                f"`actionability_after`（当前为 {act_after!r}，须取 `thesis` schema 的 "
                                "`actionability` 降级枚举值 `wait_price`、`wait_evidence` 或 `pass`）；"
                                "下一步：在门禁结果文件中补齐 `actionability_after`，"
                                "并把降级结论与赔率卡写在报告正文里。"
                            )
                        )
                else:
                    missing.append(
                        (
                            f"本轮门禁结果为未通过，但知识层 {'、'.join(req_docs)} "
                            f"自 {since.date().isoformat()} 起均无 source=tool 新版本（至少需要其一）；"
                            "下一步：v2 工作区调用 `knowledge_update` 将降级后的 `house_view.actionability` "
                            "与已完成的 `underwriting` 赔率卡写入 `thesis`；若工作区 `thesis` 仍为第 1 版且 `verdict` 非 `NO_CHANGE`，"
                            "不要单独写 v2 字段，在门禁结果文件写明 `actionability_after`、把降级结论与赔率卡写在报告正文里，"
                            "并调用 `knowledge_update` 更新 `thesis` 的第 1 版字段（如 `pillars`、`evidence`、`house_view.summary`）。"
                        )
                    )
        cond_docs = list(gate.get("knowledge_docs_any_unless_no_change") or [])
        if cond_docs and any(str(row.get("word")) != "NO_CHANGE" for row in rows):
            missing.extend(
                await _check_knowledge_unless_no_change(
                    workspace_id, cond_docs, rows, since
                )
            )
        return missing, warnings

    # The draft branch: gates passed this round, or no fresh gate-result file.
    status, text = await _read_text_diagnosed(backend, draft)
    if status == "error" or (status == "ok" and text is None):
        return [f"正式草稿读取出错（{draft}），无法判定门禁结果，请重试。"], []
    if status == "missing":
        detail = (
            "本轮门禁结果为通过，但没有正式草稿"
            if outcome == "passed"
            else "既没有本轮的门禁结果文件，也没有正式草稿"
        )
        return [
            (
                f"无法判定门禁结果：{detail} {draft}；下一步：门禁全过就写草稿并 "
                f"check_draft，门禁未过就写 {render_template(gate.get('gates_file') or 'research/{as_of}-call.gates.json', params)}"
                "（passed=false、failed_gates 各带原因）并按论点实际变化写五词结论。"
            )
        ], []
    # A draft this run did not write cannot close this run's contract — the
    # gates file said passed (or is absent), so the draft must be fresh. An
    # unreadable mtime fails closed exactly like the gates file's freshness
    # check: only an mtime affirmatively inside this run's window lets the
    # draft through (round 4 #1).
    info = await _file_info(backend, draft)
    if info.mtime_epoch is None:
        return [
            (
                f"正式草稿 {draft} 的修改时间无法读取，无法确认草稿是本轮写的，"
                "请重试。"
            )
        ], []
    if info.mtime_epoch < int(since.timestamp()) - MTIME_TOLERANCE_SECONDS:
        return [
            (
                f"正式草稿 {draft} 不是本轮写下的（修改时间早于本轮窗口），旧稿不能"
                "作为本轮门禁通过分支的交付物；下一步：本轮重新成稿并 check_draft。"
            )
        ], []
    gaps: list[str] = []
    need = gate.get("min_bytes")
    size = len((text or "").encode("utf-8"))
    if need and size < need:
        gaps.append(
            f"正式草稿过小（{draft}，{size} 字节 < {need}），疑似占位。下一步：写满该交付物。"
        )
    message = await _check_draft_sidecar(backend, draft)
    if message:
        gaps.append(message)
    return gaps, []


def _workspace_relative(path: str, workspace_dir: str | None) -> str:
    """One canonical form for a path as its writer spelled it. With a root,
    both spellings FIRST resolve to an absolute path — a relative one joins
    onto the workspace root — and only THEN ``posixpath.normpath`` collapses
    ``..``, so ``/root/../root/drafts/x.md`` and ``drafts/x.md`` meet as the
    same file; the root is compared away last. Without a root only the
    relative form is canonicalizable, so absolute spellings never match."""
    cleaned = path.strip()
    root = str(workspace_dir).rstrip("/") if workspace_dir else ""
    if not root:
        cleaned = posixpath.normpath(cleaned)
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        return cleaned
    absolute = cleaned if cleaned.startswith("/") else posixpath.join(root, cleaned)
    normalized = posixpath.normpath(absolute)
    if normalized == root or normalized.startswith(root + "/"):
        return normalized[len(root) :].lstrip("/") or "."
    return normalized  # resolves outside the workspace: a different file


def _same_workspace_path(
    recorded: Any, expected: str, workspace_dir: str | None = None
) -> bool:
    """``publish_report`` keeps the draft_path as the caller spelled it —
    relative, ``./``-prefixed, or absolute inside the workspace. Both sides
    normalize to workspace-relative and must match in full: a path merely
    ENDING in the draft (``archive/drafts/x.md``) or escaping it
    (``../Other/drafts/x.md``) is a different file."""
    if not isinstance(recorded, str):
        return False
    return _workspace_relative(recorded, workspace_dir) == _workspace_relative(
        expected, workspace_dir
    )


async def _check_published_or_awaiting(
    backend: Any,
    rule: dict[str, Any],
    params: dict[str, Any],
    workspace_id: str | None,
    user_id: str | None,
    *,
    resolved: dict[str, str] | None = None,
) -> list[str]:
    """One of the two publication states must exist: the immutable
    ``published/`` copy, or this workspace's ``awaiting_pm`` request for the
    draft. A query that cannot run is 无法核对, never a warning."""
    draft_template = render_template(rule["draft"], params)
    draft = (resolved or {}).get(draft_template, draft_template)
    published = render_template(rule["published"], params)
    info = await _file_info(backend, published)
    if info.exists and info.size > 0:
        return []
    if not workspace_id:
        return [
            (
                f"没有 published/ 副本 {published}，且缺少 workspace_id 无法查询本工作区的 "
                "awaiting_pm 发布请求；发布状态无法核对，请在公司工作区线程重试。"
            )
        ]
    try:
        from src.dalton.database.publications import list_pending_for_workspace

        requests = await list_pending_for_workspace(workspace_id, "awaiting_pm")
    except Exception as error:
        logger.warning("dalton_check_done awaiting_pm query failed", error=str(error))
        return ["发布状态无法核对（awaiting_pm 查询失败），请重试。"]
    # An autospec'd backend answers `workspace_dir` with a Mock — only a real
    # string root can anchor an absolute spelling of the draft.
    workspace_dir = getattr(backend, "workspace_dir", None)
    if not isinstance(workspace_dir, str):
        workspace_dir = None
    draft_text = await _read_text(backend, draft)
    current_draft_sha = (
        hashlib.sha256(draft_text.encode("utf-8")).hexdigest()
        if draft_text is not None
        else None
    )
    stale_request = False
    for request in requests:
        if not isinstance(request, dict):
            continue
        if str(request.get("workspace_id") or "") != str(workspace_id):
            continue
        if not _same_workspace_path(request.get("draft_path"), draft, workspace_dir):
            continue
        # Round-2 decision E: the request only counts while the draft on disk
        # still hashes to what its audit covered — same gate as the check_draft
        # sidecar and the language-review record.
        audit_info = (
            request.get("audit") if isinstance(request.get("audit"), dict) else {}
        )
        recorded_sha = str(audit_info.get("draft_sha256") or "").strip()
        if (
            not recorded_sha
            or current_draft_sha is None
            or recorded_sha != current_draft_sha
        ):
            stale_request = True
            continue
        return []
    if stale_request:
        return [
            (
                f"本工作区 draft_path={draft} 的 awaiting_pm 发布请求核验的是旧草稿"
                "（请求记录的草稿哈希与当前草稿不一致）；下一步：对最终稿重新调用 "
                "publish_report 提交发布，不得汇报发布完成。"
            )
        ]
    return [
        (
            f"既没有 published/ 副本 {published}，也没有本工作区 draft_path={draft} 的 "
            "awaiting_pm 发布请求；下一步：调用 publish_report 提交发布，或按其返回文字处理"
            "（数字核验没过时按返回的核验摘要与 .audit.md 反馈修正后重提；"
            "独立审稿需修订、返回 requested revisions: … 及必改内容时按列出的必改项修订后重提；"
            "独立审稿结论为 block（不得发布）时停止发布、草稿留在 drafts/ 并向投资经理说明（待人工处理后再重新提交，不传 request_id）；"
            "提示缺少独立审稿时草稿留在 drafts/ 并汇报未完成），不得汇报发布完成。"
        )
    ]


def _as_utc(value: Any) -> datetime | None:
    """A DB/API timestamp as tz-aware UTC, or None when it isn't one."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _check_earnings_calendar_mirror(
    backend: Any,
    rule: dict[str, Any],
    params: dict[str, Any],
    user_id: str | None,
    since: datetime,
    since_label: str,
) -> list[str]:
    """The Home ledger must be mirrored THIS round and the mirror must still
    match the file on disk.

    The mirror row keeps the ledger as jsonb (key order not preserved) and
    ``validate_earnings_calendar_ledger`` reorders keys, so both sides go
    through validation and compare by the canonical sorted-keys hash — the
    same hash ``dalton_publish_earnings_calendar`` returns."""
    if not user_id:
        return ["缺少 user_id，财报日历镜像无法核对，请重试。"]
    ledger_template = str(rule.get("ledger") or "dalton/earnings-calendar.json")
    ledger_path = render_template(ledger_template, params)
    raw = await _read_text(backend, ledger_path)
    if raw is None:
        return [
            f"台账镜像未发布或与当前台账不一致：台账 {ledger_path} 读不到（不存在或不可读），"
            "无法核对镜像；先按 SKILL 写出本轮台账，再调用 dalton_publish_earnings_calendar。"
        ]
    try:
        ledger = json.loads(raw)
    except ValueError:
        return [
            f"台账镜像未发布或与当前台账不一致：台账 {ledger_path} 不是合法 JSON；"
            "修复文件后调用 dalton_publish_earnings_calendar。"
        ]
    from src.dalton.coverage.models import (
        canonical_ledger_sha256,
        validate_earnings_calendar_ledger,
    )

    try:
        validated = validate_earnings_calendar_ledger(
            ledger, raw_bytes_len=len(raw.encode("utf-8"))
        )
    except ValueError as error:
        return [
            f"台账镜像未发布或与当前台账不一致：台账 {ledger_path} 校验不通过（{error}）；"
            "修复后调用 dalton_publish_earnings_calendar。"
        ]
    entries_map = ledger.get("entries") if isinstance(ledger, dict) else None
    if isinstance(entries_map, dict):
        for tk, ent in entries_map.items():
            if not isinstance(ent, dict):
                continue
            e_status = str(ent.get("status") or "").strip().lower()
            e_date = str(ent.get("date") or ent.get("tentative_date") or "").strip()
            e_date_status = str(ent.get("date_status") or "").strip().lower()
            if e_status in ("reported", "already_reported", "scan_failed"):
                continue
            if e_date:
                is_conf = e_status == "confirmed" and e_date_status in ("", "confirmed")
                is_pend = e_status == "pending" and (
                    e_date_status in ("estimated", "待确认")
                    or (
                        bool(ent.get("tentative_date"))
                        and e_date_status not in ("confirmed", "unannounced")
                    )
                )
                if not (is_conf or is_pend):
                    return [
                        f"台账 {ledger_path} 中 {tk} 的日期（{e_date}）未标明确认或待确认"
                        "（每个带日期的条目要么官方确认写 `status=\"confirmed\"` 且 `date_status=\"confirmed\"`，要么标为待确认写 `status=\"pending\"` 且 `date_status=\"estimated\"`）；"
                        "修复后调用 `dalton_publish_earnings_calendar`。"
                    ]
            elif e_status == "confirmed" or e_date_status == "confirmed":
                return [
                    f"台账 {ledger_path} 中 {tk} 标为 `status=\"confirmed\"` 但缺少 `date`；"
                    "修复后调用 `dalton_publish_earnings_calendar`。"
                ]
    from src.dalton.database import coverage as coverage_db

    try:
        mirror_row = await coverage_db.get_earnings_calendar_mirror(user_id)
    except Exception as error:
        logger.warning(
            "dalton_check_done mirror query failed", error=str(error)
        )
        return ["财报日历镜像无法核对（数据库查询失败），请重试。"]
    if not isinstance(mirror_row, dict) or not isinstance(
        mirror_row.get("ledger"), dict
    ):
        return [
            "台账镜像未发布或与当前台账不一致：服务端还没有当前用户的财报日历镜像；"
            "调用 dalton_publish_earnings_calendar 发布。"
        ]
    published = _as_utc(mirror_row.get("published_at"))
    if published is None or published < since:
        return [
            f"台账镜像未发布或与当前台账不一致：镜像的发布时间不在本轮窗口内"
            f"（自 {since_label} 起）；本轮调用 dalton_publish_earnings_calendar 重新发布。"
        ]
    if canonical_ledger_sha256(mirror_row["ledger"]) != canonical_ledger_sha256(
        validated
    ):
        return [
            "台账镜像未发布或与当前台账不一致：镜像内容与当前台账文件不同"
            "（台账在发布后被修改）；调用 dalton_publish_earnings_calendar 重新发布。"
        ]
    return []


def _iso_week_key(moment: datetime, tz: Any) -> str:
    """`YYYY-Www` for ``moment`` in the automation timezone — the calendar
    probe's own signal_key shape (probe_calendar)."""
    local = moment.astimezone(tz)
    iso_year, iso_week, _ = local.date().isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


async def _check_calendar_wake_signal(
    rule: dict[str, Any],
    user_id: str | None,
) -> list[str]:
    """This week's calendar wake signal must not be left open.

    No wakeup context reaches the tool (the `<dalton_wake>` directive rides
    the turn's messages, not the graph config), so the signal row itself
    decides. The probe writes ``weekly:<ISO week>`` into the caller's Home
    workspace the moment the weekly automation fires, and the SKILL closes it
    on EVERY refresh (woken or manual), so: the CURRENT week's row (check
    time, automation timezone — the same week the agent computes) in state
    ``pending`` or ``woken`` means this round owes a close. ``resolved`` is
    closed; ``expired`` is a past round's leftover, not this round's debt.
    No row means nothing woke this week and nothing is owed."""
    if not user_id:
        return ["缺少 user_id，财报日历唤醒信号无法核对，请重试。"]
    from src.dalton.auth import resolve_caller_home_workspace_id

    try:
        home_ws_id = await resolve_caller_home_workspace_id(user_id)
    except Exception as error:
        logger.warning(
            "dalton_check_done home workspace resolve failed", error=str(error)
        )
        return ["Home 工作区无法解析，财报日历唤醒信号无法核对，请重试。"]
    probe = str(rule.get("probe") or "calendar").strip() or "calendar"
    from src.dalton.settings import get_dalton_settings

    try:
        tz = ZoneInfo(get_dalton_settings().timezone)
    except Exception:
        tz = timezone.utc
    week_key = _iso_week_key(datetime.now(timezone.utc), tz)
    from src.dalton.database import watch as watch_db

    try:
        row = await watch_db.get_signal_by_key(
            home_ws_id, probe, f"weekly:{week_key}"
        )
    except Exception as error:
        logger.warning(
            "dalton_check_done calendar signal query failed", error=str(error)
        )
        return ["财报日历唤醒信号无法核对（数据库查询失败），请重试。"]
    if not isinstance(row, dict):
        return []
    status = str(row.get("status") or "").strip().lower()
    if status in ("resolved", "expired"):
        return []
    return [
        (
            f"本周财报日历唤醒信号 weekly:{week_key}（probe={probe}）尚未关闭"
            f"（当前状态 {status or '未知'}）；下一步：调用 dalton_resolve_signals("
            f'signal_keys=["weekly:{week_key}"], probe="{probe}", ...) 关闭；'
            "若返回 resolved_count=0（未匹配到未关闭信号），在总结里如实说明"
            "信号可能早已关闭或仍开着，不要原样反复重试。"
        )
    ]


async def run_check_done(
    *,
    workflow: str,
    params: dict[str, Any],
    backend: Any,
    workspace_id: str | None,
    user_id: str | None = None,
    run_id: str | None = None,
    thread_id: str | None = None,
    conversation_run_id: str | None = None,
    mcp_registry: Any | None = None,
) -> dict[str, Any]:
    """The whole read-only check; returns ``{done, missing, warnings, checked}``.

    Any internal failure is reported as a ``missing`` entry — the tool never
    raises, never writes, and never lets a failed check read as a pass."""
    missing: list[str] = []
    warnings: list[str] = []
    checked: dict[str, Any] = {
        "workflow": workflow,
        "since": _today_start_utc().date().isoformat(),
        "run_id": run_id,
    }

    try:
        from src.dalton.content_assembly import resolve_discovered_servers_for_assembly

        contract = load_contract(
            workflow,
            discovered_servers=resolve_discovered_servers_for_assembly(mcp_registry),
        )
        signed_run_args, resolved_run_dir = (
            await _load_run_args_with_dir(backend, workflow, run_id, thread_id)
            if backend is not None
            else (None, None)
        )
        # Honor ONLY a verified server-signed internal-memory decision bound to
        # this run's `(short_thread_id, run_id)` in `args.json`, so skipping
        # internal-memory retrieval when no workspace connector was discovered
        # passes check_done while forged/tampered decisions are rejected.
        contract = _apply_run_internal_memory_decision(
            contract,
            signed_run_args,
            run_dir=resolved_run_dir,
            run_id=run_id,
            thread_id=thread_id,
        )
        # The launch path resolves ``as_of`` to a concrete trading day before
        # the script runs; the closing check inherits that effective date from
        # the run's own ``args.json`` so the caller's original params (which
        # may omit as_of or say "latest") still find the run's artifacts —
        # never recomputed here, the run's record is the truth.
        shared_run_ctx: _VerifiedRunContext | None = None
        if backend is not None and isinstance(params, dict):
            located_run_dir: str | None = None
            run_dir_err: str | None = None
            run_args: dict[str, Any] | None = None
            args_err: str | None = None
            allow_term = _allow_terminated_manual(workflow, params, run_id)
            try:
                located_run_dir, run_dir_err = await _resolve_located_run_dir(
                    backend,
                    workflow,
                    run_id,
                    thread_id,
                    allow_terminated_manual=allow_term,
                )
            except _CannotVerify as exc:
                run_dir_err = str(exc)
            shared_run_ctx = _VerifiedRunContext(
                workflow=workflow,
                run_id=run_id.strip() if isinstance(run_id, str) and run_id.strip() else None,
                thread_id=thread_id,
                allow_terminated_manual=allow_term,
                run_dir=located_run_dir,
                run_dir_error=run_dir_err,
            )
            if located_run_dir is not None:
                run_args, args_err = await _read_run_args_checked(
                    backend, located_run_dir
                )
            elif workflow != "earnings-deep-update":
                # Non-deep runs whose status.json was not written still inherit
                # launch args (while a present mismatching status.json stays rejected).
                run_args = await _load_run_args(backend, workflow, run_id, thread_id)

            current = params.get("as_of")
            if not (
                isinstance(current, str)
                and current.strip()
                and current.strip() != "latest"
            ):
                inherited = (
                    run_args.get("as_of").strip()
                    if isinstance(run_args, dict)
                    and isinstance(run_args.get("as_of"), str)
                    and run_args.get("as_of").strip()
                    and run_args.get("as_of").strip() != "latest"
                    else None
                )
                if inherited:
                    params = {**params, "as_of": inherited}
            deep_args_valid = True
            if workflow == "earnings-deep-update":
                if located_run_dir is not None and args_err is not None:
                    deep_args_valid = False
                    missing.append(
                        f"已定位到深度链运行（{located_run_dir}），但启动记录无法读取（{args_err}）；"
                        "无法确认启动时是否传入 model_path，完成核对不予放行。"
                    )
                elif located_run_dir is None and run_dir_err is not None:
                    deep_args_valid = False
                    missing.append(
                        f"深度链运行目录核验失败（{run_dir_err}），无法读取启动记录（args.json），完成核对不予放行。"
                    )
                elif located_run_dir is not None and isinstance(run_args, dict):
                    deep_args_err = _validate_deep_run_args(
                        run_args, params, f"{located_run_dir}/args.json"
                    )
                    if deep_args_err is not None:
                        deep_args_valid = False
                        missing.append(deep_args_err)
            if (
                workflow in ("company-model", "earnings-deep-update")
                and isinstance(run_args, dict)
                and (workflow != "earnings-deep-update" or deep_args_valid)
            ):
                raw_launched_mp = run_args.get("model_path")
                launched_mp = (
                    raw_launched_mp.strip()
                    if isinstance(raw_launched_mp, str) and raw_launched_mp.strip()
                    else None
                )
                has_mp_key = "model_path" in params
                raw_caller_mp = params.get("model_path")
                caller_mp = (
                    raw_caller_mp.strip()
                    if isinstance(raw_caller_mp, str) and raw_caller_mp.strip()
                    else None
                )
                if launched_mp is not None:
                    if has_mp_key and caller_mp is None:
                        missing.append(
                            f"收尾参数 model_path 与本次运行启动记录（args.json）冲突："
                            f"启动时传了 model_path={launched_mp!r}，收尾不能传空跳过模型核对。"
                        )
                    elif caller_mp is not None and posixpath.normpath(caller_mp) != posixpath.normpath(launched_mp):
                        missing.append(
                            f"收尾参数 model_path（{caller_mp!r}）与本次运行启动记录（args.json 中的 {launched_mp!r}）冲突。"
                        )
                    # Authoritative branch decision comes from this run's args.json.
                    params = {**params, "model_path": launched_mp}
                elif workflow == "earnings-deep-update" and caller_mp is not None:
                    missing.append(
                        f"收尾参数 model_path（{caller_mp!r}）与本次运行启动记录（args.json 未传 model_path）冲突。"
                    )
        gap_params = missing_params(contract, params)
        if gap_params:
            return {
                "done": False,
                "missing": [
                    f"缺少必需参数 '{p}'（params 必须与启动 RunWorkflow/skill 时一致）。"
                    for p in gap_params
                ],
                "warnings": [],
                "checked": checked,
            }
        if backend is None:
            return {
                "done": False,
                "missing": ["当前没有可用的文件后端，无法核对工作区产物。"],
                "warnings": [],
                "checked": checked,
            }
        # 公司级路由指引放 missing 首位（ada64139 复盘）：ticker 属于另一个
        # 工作区、或产物根目录越出当前工作区时，按本工作区找文件必然一堆
        # "不存在"，先指路再列缺项。只对公司级流程生效（与启动检查同一份
        # 名单），backend 的 workspace_dir 是越界判定的锚定根。
        from src.dalton.workflows.company_routing import routing_hint_for_check

        routing_hint = await routing_hint_for_check(
            params,
            user_id,
            workspace_id,
            workflow=workflow,
            workspace_root=getattr(backend, "workspace_dir", None),
            backend=backend,
        )
        if routing_hint:
            missing.append(routing_hint)
        # One window feeds both the stage artifact variants and the closing
        # checks, so a variant accepted by mtime is the same run the verdict
        # window counts.
        since, since_gaps = await _closing_since(
            backend,
            contract["name"],
            params,
            run_id,
            thread_id,
            conversation_run_id,
            run_ctx=shared_run_ctx,
        )
        post_done_cleanups: list[str] = []
        stage_missing, stage_warnings, _draft, resolved = await _check_stages(
            contract,
            params,
            backend,
            run_id,
            thread_id,
            since_epoch=int(since.timestamp()),
            post_done_cleanups=post_done_cleanups,
            run_ctx=shared_run_ctx,
        )
        missing.extend(stage_missing)
        warnings.extend(stage_warnings)
        close_missing, close_warnings, since_label = await _check_closing(
            contract,
            params,
            backend,
            workspace_id,
            user_id,
            run_id,
            thread_id,
            conversation_run_id=conversation_run_id,
            since=since,
            since_gaps=since_gaps,
            resolved=resolved,
            run_ctx=shared_run_ctx,
        )
        missing.extend(close_missing)
        warnings.extend(close_warnings)
        checked["since"] = since_label
        # Clean up this round's intermediate/temp modeling artifacts ONLY AFTER
        # every stage, ledger, verify-done, knowledge registration, and closing
        # gate has passed (done == True).
        if not missing and post_done_cleanups:
            for cleanup_cmd in post_done_cleanups:
                try:
                    await _run_command(backend, cleanup_cmd)
                except Exception as cleanup_err:
                    logger.debug(
                        "post-check_done modeling cleanup skipped",
                        workflow=workflow,
                        error=str(cleanup_err),
                    )
    except ContractError:
        missing.append(f"{workflow} 尚未定义完成契约")
    except Exception as error:
        logger.warning("dalton_check_done failed", workflow=workflow, error=str(error))
        missing.append(f"核对过程出错（{type(error).__name__}），无法核对，请重试。")

    return {
        "done": not missing,
        "missing": missing,
        "warnings": warnings,
        "checked": checked,
    }


# Home (Chief of Staff) runs only the weekly review and earnings calendar; the
# company workflows' contracts need a workspace's knowledge layer, so that role
# may not check them.
_ROLE_WORKFLOWS: dict[str, frozenset[str]] = {
    "chief_of_staff": frozenset({"weekly-coverage-review", "dalton-earnings-calendar"}),
}


def create_check_done_tools(
    filesystem_backend: Any = None,
    *,
    role: str = "analyst",
    mcp_registry: Any | None = None,
) -> list[BaseTool]:
    """Build ``[dalton_check_done]`` bound to ``filesystem_backend``; a role
    listed in ``_ROLE_WORKFLOWS`` may only check those workflows."""
    allowed = _ROLE_WORKFLOWS.get(role)

    @tool("dalton_check_done")
    async def _dalton_check_done(
        workflow: str,
        params: dict[str, Any],
        run_id: str | None = None,
        *,
        config: RunnableConfig,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> str:
        """对照完成契约核对一次 workflow 或多步 skill 是否全部完成，汇报完成前必须调用。

        `workflow` 传工作流名（`"initial-coverage"`、`"full-coverage"`、`"bullbear-doc"`、`"earnings-deep-update"`、`"company-model"`、`"weekly-coverage-review"`、`"topic-research"` 之一）或多步技能名（`"dalton-earnings-preview"`、`"dalton-earnings-flash"`、`"dalton-stock-move"`、`"dalton-filing-review"`、`"dalton-thesis-delta"`、`"dalton-sector-delta"`、`"dalton-call"`、`"dalton-publish"`、`"dalton-earnings-calendar"` 之一，`params` 按该技能收尾段所列），`params` 用启动时的同一组参数；`run_id` 传本次运行的任务 ID（`.progress.json` 或无模型 `earnings-deep-update` 运行 `.progress.no-model.json` 的 `run_id`），不传则取本线程最近一次同名工作流的运行记录。
        `workflow.enabled` 关闭、按技能说明手动执行时，`params` 加 `"manual": true`，审稿改为核对技能指定的 `review.json`。
        只读不改：重查文件、哈希、校验脚本、知识层版本、`verdict`、本次运行的审稿 `pass` 与两轮语言审查记录。`done=false` 时先按 `missing` 补齐再查；补不了的只能汇报“未完成”。
        Returns: JSON `{done, missing, warnings}`，`missing` 为中文缺项说明与下一步操作。
        """
        if allowed is not None and workflow not in allowed:
            return orjson.dumps(
                {
                    "done": False,
                    "missing": [f"该角色只能核对 {'、'.join(sorted(allowed))}"],
                    "warnings": [],
                    "checked": {"workflow": workflow},
                },
                option=orjson.OPT_INDENT_2,
            ).decode("utf-8")
        user_id, workspace_id, thread_id, conversation_run_id = _extract_run_identity(
            config
        )
        if not isinstance(params, dict):
            params = {"as_of": params}
        try:
            result = await run_check_done(
                workflow=workflow,
                params=params,
                backend=filesystem_backend,
                workspace_id=workspace_id,
                user_id=user_id,
                run_id=run_id,
                thread_id=thread_id,
                conversation_run_id=conversation_run_id,
                mcp_registry=mcp_registry,
            )
        except Exception as error:
            result = {
                "done": False,
                "missing": [f"工具内部错误（{type(error).__name__}），无法核对，请重试。"],
                "warnings": [],
                "checked": {"workflow": workflow},
            }
        return orjson.dumps(result, option=orjson.OPT_INDENT_2).decode("utf-8")

    return [_dalton_check_done]


_DEFAULT_CHECK_DONE_TOOLS = create_check_done_tools(None)
dalton_check_done = _DEFAULT_CHECK_DONE_TOOLS[0]
