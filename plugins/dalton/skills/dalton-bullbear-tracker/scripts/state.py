#!/usr/bin/env python3
"""Local bull/bear tracker review records and X-pool edits. Stdlib only."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SKILL_DIR = Path(__file__).resolve().parent.parent
MAX_NEW_AUTHORS = 3
THESIS_REL = "research/tracker/thesis.md"
POOL_REL = "research/tracker/x_pool.json"
AUTHORS_REL = "research/tracker/x_authors.json"
PROFILE_FIELDS = ("name", "bio", "followers", "rest_id")
SEND_STATUS = frozenset({"pending", "unknown", "failed", "sent", "not_required"})
CONTENT_KINDS = frozenset({"cards", "failure_text"})
_PERMANENT_CARD_REJECTION_CODES = frozenset(
    {
        "card_invalid",
        "card_limit_exceeded",
        "200621",
    }
)
_UNCERTAIN_DELIVERY_CODES = frozenset(
    {
        "delivery_uncertain",
        "unknown",
        "in_flight",
        "partial",
        "gateway_restarted",
    }
)
_PERMANENT_CARD_REJECTION_RE = re.compile(
    r"(?:\b200621\b|parse\s+card\s+json\s+err|card_invalid|card_limit_exceeded)",
    re.IGNORECASE,
)
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_LOG_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}) \| "
    r"(?P<run_id>\d{8}-\d{4}) \| material=(?P<material>[^|\s]+) \| "
    r"(?P<summary>.*)$"
)


class StateError(Exception):
    def __init__(self, status: str, message: str) -> None:
        self.status = status
        self.message = message
        super().__init__(message)


def _inside(workspace: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(workspace.resolve())
    except (OSError, ValueError):
        return False
    return True


def open_workspace(raw: str | Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    resolved = path.resolve()
    if ".openclaw" in path.parts or ".openclaw" in resolved.parts:
        raise StateError("openclaw_root", "拒绝读写旧目录")
    if not resolved.is_dir():
        raise StateError("workspace_not_directory", "工作区不是目录")
    return resolved


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or _RUN_ID_RE.fullmatch(run_id) is None or ".." in run_id:
        raise StateError("bad_run_id", "run_id 只能是一段不含路径的字母、数字、点、下划线或连字符")
    return run_id


def ensure_relative(workspace: Path, raw: str) -> Path:
    relative = Path(raw)
    if not raw or relative.is_absolute() or ".." in relative.parts:
        raise StateError("path_escape", "路径必须留在工作区内")
    current = workspace
    for part in relative.parts:
        if part in ("", ".", ".."):
            raise StateError("path_escape", "路径必须留在工作区内")
        current = current / part
        if current.is_symlink() and not _inside(workspace, current):
            raise StateError("symlink_escape", "符号链接指向工作区外")
        if current.is_symlink():
            current = current.resolve()
            if not _inside(workspace, current):
                raise StateError("symlink_escape", "符号链接指向工作区外")
    if not _inside(workspace, current):
        raise StateError("path_escape", "路径必须留在工作区内")
    return current


def _load_tracker_config() -> Any:
    path = Path(__file__).resolve().parent / "tracker_config.py"
    name = "dalton_bullbear_tracker_config"
    cached = sys.modules.get(name)
    if cached is not None and getattr(cached, "__file__", None) == str(path):
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"找不到共享配置模块 {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def supported_tickers() -> tuple[str, ...]:
    return _load_tracker_config().supported_tickers(skill_dir=SKILL_DIR)


def resolve_rules_path(ticker: str, workspace: Path | str | None = None) -> tuple[Path, str]:
    cfg_mod = _load_tracker_config()
    try:
        resolved, source = cfg_mod.resolve_rules_path(
            ticker, workspace=workspace, skill_dir=SKILL_DIR, strict=True
        )
    except cfg_mod.RulesPathError as exc:
        raise StateError(exc.status, exc.message) from exc
    if resolved is None or source is None:
        raise StateError("rules_missing", f"找不到 {ticker} 的公司规则文件")
    return resolved, source


def resolve_ticker(raw: str | None = None) -> str:
    # 省略参数时仍默认 MSFT。显式空白不能再落成 MSFT。
    if raw is None:
        return "MSFT"
    chosen = str(raw).strip().upper()
    if chosen not in supported_tickers():
        raise StateError("unsupported_ticker", f"不支持的 ticker：{chosen or '空'}")
    return chosen


def normalize_handle(handle: str) -> str:
    text = handle.strip().lstrip("@").strip()
    if not text or "/" in text or "\\" in text or ".." in text or any(char.isspace() for char in text):
        raise StateError("bad_handle", "handle 需要是不含路径的账号")
    return text.lower()


@contextmanager
def workspace_lock(workspace: Path, ticker: str = "MSFT") -> Iterator[None]:
    chosen = resolve_ticker(ticker)
    tracker = workspace / "research" / "tracker"
    tracker.mkdir(parents=True, exist_ok=True)
    # 线上 MSFT 锁文件名是 .msft-collect.lock，由 ticker 小写推出，不要改成别的文件名。
    lock_path = tracker / f".{chosen.lower()}-collect.lock"
    if not _inside(workspace, lock_path):
        raise StateError("path_escape", "锁文件越出工作区")
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def atomic_write_text(workspace: Path, path: Path, text: str) -> None:
    if not _inside(workspace, path.parent):
        raise StateError("path_escape", "拒绝写入工作区外")
    if path.is_symlink():
        raise StateError("symlink_escape", "拒绝透过符号链接写入")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def _load_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    if path.is_symlink():
        raise StateError("symlink_escape", f"拒绝透过符号链接读取：{path.name}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateError("state_unreadable", f"{path.name} 无法读取") from exc
    if not isinstance(data, dict):
        raise StateError("state_unreadable", f"{path.name} 必须是对象")
    return data


def _packet_path(workspace: Path, run_id: str) -> Path:
    run_id = validate_run_id(run_id)
    return ensure_relative(workspace, f"research/tracker/{run_id}/packet.json")


def _require_packet(workspace: Path, run_id: str, ticker: str) -> str:
    """Packet must exist and name the same company as ``ticker``. Does not create files."""
    chosen = resolve_ticker(ticker)
    packet = _packet_path(workspace, run_id)
    if packet.is_symlink() or not packet.is_file():
        raise StateError("packet_missing", "运行目录没有 packet.json")
    raw = _load_object(packet).get("ticker")
    found = raw.strip().upper() if isinstance(raw, str) else ""
    if found != chosen:
        raise StateError("company_mismatch", f"数据包公司是 {found or '空'}，本命令只处理 {chosen}")
    return packet.parent.name


def _reject_foreign_packet(workspace: Path, run_id: str, ticker: str) -> str:
    """Failure reviews may omit packet.json. A packet that exists must match ``ticker``."""
    run_id = validate_run_id(run_id)
    packet = _packet_path(workspace, run_id)
    if packet.is_symlink():
        raise StateError("symlink_escape", "拒绝透过符号链接读取：packet.json")
    if not packet.is_file():
        return run_id
    return _require_packet(workspace, run_id, ticker)


def _recorded_company(record: dict[str, Any]) -> str:
    """A review with no ticker is a legacy MSFT record. Any other value must match exactly."""
    recorded = record.get("ticker")
    if recorded is None:
        return "MSFT"
    if isinstance(recorded, str) and recorded.strip():
        return recorded.strip().upper()
    return ""


def _reject_review_company(existing: dict[str, Any], chosen: str) -> None:
    company = _recorded_company(existing)
    if company != chosen:
        raise StateError("company_mismatch", f"恢复记录公司是 {company or '空'}，本命令只处理 {chosen}")


def _moment(now: datetime | None) -> datetime:
    moment = now or datetime.now(ET)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ET)
    return moment.astimezone(ET).replace(microsecond=0)


def _one_line(value: str, status: str, message: str, limit: int = 500) -> str:
    text = value.strip()
    if not text or "\n" in text or len(text) > limit:
        raise StateError(status, message)
    return text


def _norm_list(items: Any) -> list[str]:
    if not isinstance(items, list):
        raise StateError("state_unreadable", "账号修改记录无法读取")
    found: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        try:
            norm = normalize_handle(item)
        except StateError:
            continue
        if norm not in found:
            found.append(norm)
    return found


def _usable(value: Any) -> bool:
    return value not in (None, "") and not isinstance(value, (dict, list, bool))


def _find_author(authors: dict[str, Any], norm: str) -> dict[str, Any]:
    matches: list[dict[str, Any]] = []
    for key, value in authors.items():
        if not isinstance(value, dict):
            continue
        names = [str(key)]
        handle = value.get("handle")
        if isinstance(handle, str):
            names.append(handle)
        norms: set[str] = set()
        for name in names:
            try:
                norms.add(normalize_handle(name))
            except StateError:
                continue
        if norm in norms:
            matches.append(value)
    if len(matches) == 1:
        return matches[0]
    return {}


def _pool_entry(pool: dict[str, Any], norm: str) -> tuple[str | None, dict[str, Any]]:
    matches: list[str] = []
    for key in pool:
        try:
            if normalize_handle(str(key)) == norm:
                matches.append(str(key))
        except StateError:
            continue
    if len(matches) > 1:
        raise StateError("x_handle_conflict", "账号池里有多个键对应同一作者")
    if not matches:
        return None, {}
    key = matches[0]
    entry = pool[key]
    if not isinstance(entry, dict):
        raise StateError("bad_pool", "账号记录必须是对象")
    return key, dict(entry)


def _apply_profile(entry: dict[str, Any], authors: dict[str, Any], norm: str) -> None:
    cache = _find_author(authors, norm)
    copied = False
    for field in PROFILE_FIELDS:
        if _usable(entry.get(field)):
            continue
        if _usable(cache.get(field)):
            entry[field] = cache[field]
            copied = True
    if not any(_usable(entry.get(field)) for field in PROFILE_FIELDS):
        entry["profile_status"] = "missing"
    elif copied:
        entry["profile_status"] = "cached"
    elif "profile_status" not in entry:
        entry["profile_status"] = "present"


def _merge_tickers(entry: dict[str, Any], incoming: list[str], ticker: str = "MSFT") -> None:
    current = entry.get("tickers", [])
    if current is None:
        current = []
    if not isinstance(current, list) or any(not isinstance(item, str) for item in current):
        raise StateError("bad_pool", "tickers 必须是字符串列表")
    merged = list(current)
    seen = {item.upper() for item in merged}
    for item in incoming:
        if item.upper() not in seen:
            merged.append(item)
            seen.add(item.upper())
    allowed = {ticker.upper(), "ALL"}
    if not any(item.upper() in allowed for item in merged):
        raise StateError("ticker_scope", f"账号池只维护 {ticker.upper()} 或 ALL")
    entry["tickers"] = merged


def _parse_tickers(raw: str) -> list[str]:
    items = [part.strip().upper() for part in raw.split(",") if part.strip()]
    if not items or any(re.fullmatch(r"[A-Z][A-Z0-9._-]{0,15}", item) is None for item in items):
        raise StateError("bad_tickers", "tickers 需要是股票代码")
    return items


def _load_changes(workspace: Path, run_id: str) -> dict[str, Any]:
    path = workspace / "research" / "tracker" / run_id / "x_pool_changes.json"
    raw = _load_object(path)
    if raw.get("run_id") not in (None, run_id) and raw:
        raise StateError("run_mismatch", "本轮账号记录属于另一个 run_id")
    changes = dict(raw)
    changes["run_id"] = run_id
    changes["added"] = _norm_list(raw.get("added", []))
    changes["removed"] = _norm_list(raw.get("removed", []))
    return changes


def _store_pool(workspace: Path, pool: dict[str, Any], changes: dict[str, Any], run_id: str) -> None:
    atomic_write_text(
        workspace,
        workspace / "research" / "tracker" / run_id / "x_pool_changes.json",
        _dump(changes),
    )
    atomic_write_text(workspace, workspace / POOL_REL, _dump(pool))


def add_author(
    workspace: Path | str,
    run_id: str,
    handle: str,
    tickers: str,
    reason: str,
    now: datetime | None = None,
    ticker: str = "MSFT",
) -> dict[str, Any]:
    root = open_workspace(workspace)
    chosen = resolve_ticker(ticker)
    run_id = _require_packet(root, run_id, chosen)
    norm = normalize_handle(handle)
    incoming = _parse_tickers(tickers)
    basis = _one_line(reason, "bad_reason", "研究依据需要一行非空文字")
    with workspace_lock(root, chosen):
        pool = _load_object(root / POOL_REL)
        authors = _load_object(root / AUTHORS_REL)
        changes = _load_changes(root, run_id)
        old_key, entry = _pool_entry(pool, norm)
        was_active = bool(entry) and entry.get("active", True) is not False
        added = list(changes["added"])
        counted = False
        if norm not in added and not was_active:
            if len(added) >= MAX_NEW_AUTHORS:
                raise StateError("author_cap", "本轮最多新增 3 位作者")
            added.append(norm)
            counted = True
        changes["added"] = added
        if not entry.get("added_at"):
            entry["added_at"] = _moment(now).date().isoformat()
        entry["active"] = True
        entry["reason"] = basis
        _merge_tickers(entry, incoming, chosen)
        _apply_profile(entry, authors, norm)
        updated = dict(pool)
        if old_key is not None and old_key != norm:
            updated.pop(old_key, None)
        updated[norm] = entry
        _store_pool(root, updated, changes, run_id)
    return {
        "ok": True,
        "handle": norm,
        "active": True,
        "counted": counted,
        "added_count": len(added),
        "profile_status": entry.get("profile_status"),
    }


def remove_author(
    workspace: Path | str,
    run_id: str,
    handle: str,
    reason: str,
    now: datetime | None = None,
    ticker: str = "MSFT",
) -> dict[str, Any]:
    root = open_workspace(workspace)
    chosen = resolve_ticker(ticker)
    run_id = _require_packet(root, run_id, chosen)
    norm = normalize_handle(handle)
    basis = _one_line(reason, "bad_reason", "移出原因需要一行非空文字")
    with workspace_lock(root, chosen):
        pool = _load_object(root / POOL_REL)
        changes = _load_changes(root, run_id)
        old_key, entry = _pool_entry(pool, norm)
        if old_key is None:
            raise StateError("author_missing", "账号池里没有这个作者")
        entry["active"] = False
        entry["removed_at"] = _moment(now).isoformat(timespec="seconds")
        entry["removed_reason"] = basis
        removed = list(changes["removed"])
        if norm not in removed:
            removed.append(norm)
        changes["removed"] = removed
        updated = dict(pool)
        if old_key != norm:
            updated.pop(old_key, None)
        updated[norm] = entry
        _store_pool(root, updated, changes, run_id)
    return {"ok": True, "handle": norm, "active": False, "removed_count": len(removed)}


def save_review(
    workspace: Path | str,
    run_id: str,
    *,
    material: str,
    summary: str,
    report_run_id: str,
    send_status: str,
    card_json: str | None = None,
    thesis_path: str = THESIS_REL,
    thesis_sha256: str | None = None,
    content_kind: str | None = None,
    ticker: str = "MSFT",
    send_error: str | None = None,
    rebuild_report_run_id: str | None = None,
    rebuild_card_json: str | None = None,
) -> dict[str, Any]:
    root = open_workspace(workspace)
    chosen = resolve_ticker(ticker)
    report_run_id = validate_run_id(report_run_id)
    if material not in {"yes", "no"}:
        raise StateError("bad_material", "material 只能是 yes 或 no")
    if send_status not in SEND_STATUS:
        raise StateError("bad_send_status", "send_status 不在允许的状态里")
    if content_kind is not None and content_kind not in CONTENT_KINDS:
        raise StateError("bad_content_kind", "content_kind 只能是 cards 或 failure_text")
    # Early transport failure has no packet. Cards and any review that names a card still do.
    # A packet that does exist must name this company, and the check happens before any write.
    failure_only = content_kind == "failure_text" and not card_json
    if failure_only:
        run_id = _reject_foreign_packet(root, run_id, chosen)
        ensure_relative(root, f"research/tracker/{run_id}/review.json")
    else:
        run_id = _require_packet(root, run_id, chosen)
    rel = f"research/tracker/{run_id}/review.json"
    target = root / rel
    # An existing review can outlive its packet. Compare companies before the thesis read and the lock.
    if target.is_file() and not target.is_symlink():
        _reject_review_company(_load_object(target), chosen)
    text = _one_line(summary, "bad_summary", "summary 需要一行非空文字")
    error_note: str | None = None
    if send_error is not None:
        error_note = _one_line(send_error, "bad_send_error", "send_error 需要一行非空文字")
    rebuild_id: str | None = None
    if rebuild_report_run_id is not None:
        rebuild_id = validate_run_id(rebuild_report_run_id)
        if rebuild_id == report_run_id:
            raise StateError("bad_rebuild_report_run_id", "重生成卡片的 report_run_id 必须与原标识不同")
    thesis = ensure_relative(root, thesis_path)
    if thesis.is_symlink() or not thesis.is_file():
        raise StateError("thesis_missing", "工作底稿不存在")
    digest = hashlib.sha256(thesis.read_bytes()).hexdigest()
    if thesis_sha256 is not None and thesis_sha256.lower() != digest:
        raise StateError("thesis_hash_mismatch", "底稿哈希与文件不一致")
    card_rel = None
    if card_json:
        ensure_relative(root, card_json)
        card_rel = card_json
    rebuild_card_rel = None
    if rebuild_card_json:
        ensure_relative(root, rebuild_card_json)
        rebuild_card_rel = rebuild_card_json
    with workspace_lock(root, chosen):
        if target.is_symlink():
            raise StateError("symlink_escape", "拒绝透过符号链接写入恢复记录")
        if target.exists():
            if not target.is_file():
                raise StateError("state_unreadable", "review.json 必须是文件")
            existing = _load_object(target)
            card_rel, content_kind, material, rebuild_id, rebuild_card_rel = _merge_review_identity(
                existing,
                run_id=run_id,
                report_run_id=report_run_id,
                card_rel=card_rel,
                content_kind=content_kind,
                material=material,
                thesis_path=thesis_path,
                ticker=chosen,
                rebuild_report_run_id=rebuild_id,
                rebuild_card_rel=rebuild_card_rel,
            )
            if error_note is None and send_status == "failed":
                prior_err = existing.get("send_error")
                if isinstance(prior_err, str) and prior_err.strip():
                    error_note = prior_err.strip()
        record: dict[str, Any] = {
            "run_id": run_id,
            "material": material,
            "summary": text,
            "thesis_path": thesis_path,
            "thesis_sha256": digest,
            "report_run_id": report_run_id,
            "card_json": card_rel,
            "send_status": send_status,
            "content_kind": content_kind,
            "ticker": chosen,
        }
        if rebuild_id:
            record["rebuild_report_run_id"] = rebuild_id
        if rebuild_card_rel:
            record["rebuild_card_json"] = rebuild_card_rel
        if error_note and send_status != "sent":
            record["send_error"] = error_note
        atomic_write_text(root, target, _dump(record))
    return {"ok": True, "path": rel, "review": record}


def _merge_review_identity(
    existing: dict[str, Any],
    *,
    run_id: str,
    report_run_id: str,
    card_rel: str | None,
    content_kind: str | None,
    material: str,
    thesis_path: str,
    ticker: str,
    rebuild_report_run_id: str | None = None,
    rebuild_card_rel: str | None = None,
) -> tuple[str | None, str | None, str, str | None, str | None]:
    """Keep the first run, report, card, and company. send_status and one rebuild record may update."""
    _reject_review_company(existing, ticker)
    if existing.get("run_id") != run_id or existing.get("report_run_id") != report_run_id:
        raise StateError("review_identity_conflict", "已有恢复记录的运行和报告标识保持不变")
    if existing.get("material") not in (None, material):
        raise StateError("review_identity_conflict", "已有恢复记录的 material 保持不变")
    prior_thesis = existing.get("thesis_path")
    if prior_thesis not in (None, thesis_path):
        raise StateError("review_identity_conflict", "已有恢复记录的底稿路径保持不变")
    prior_card = existing.get("card_json")
    if prior_card:
        if card_rel not in (None, prior_card):
            raise StateError("review_identity_conflict", "已有恢复记录的卡片路径保持不变")
        card_rel = prior_card
    prior_kind = existing.get("content_kind")
    if prior_kind:
        if content_kind not in (None, prior_kind):
            raise StateError("review_identity_conflict", "已有恢复记录的 content_kind 保持不变")
        content_kind = prior_kind
    prior_rebuild_id = existing.get("rebuild_report_run_id")
    if prior_rebuild_id:
        if rebuild_report_run_id not in (None, prior_rebuild_id):
            raise StateError("review_identity_conflict", "已有恢复记录的重生成报告标识保持不变")
        rebuild_report_run_id = prior_rebuild_id
    prior_rebuild_card = existing.get("rebuild_card_json")
    if prior_rebuild_card:
        if rebuild_card_rel not in (None, prior_rebuild_card):
            raise StateError("review_identity_conflict", "已有恢复记录的重生成卡片路径保持不变")
        rebuild_card_rel = prior_rebuild_card
    return card_rel, content_kind, material, rebuild_report_run_id, rebuild_card_rel


def _committed_ids(workspace: Path) -> set[str]:
    log = workspace / "research" / "tracker" / "updates.log"
    if not log.is_file() or log.is_symlink():
        return set()
    found: set[str] = set()
    for line in log.read_text(encoding="utf-8").splitlines():
        match = _LOG_RE.match(line)
        if match:
            found.add(match.group("run_id"))
    return found


def _safe_complete_packet(packet_path: Path, company: str = "MSFT") -> str | None:
    """Run id for a finished company packet stored in its own run directory."""
    if packet_path.is_symlink() or not packet_path.is_file():
        return None
    run_dir = packet_path.parent
    if run_dir.is_symlink():
        return None
    run_id = run_dir.name
    try:
        validate_run_id(run_id)
    except StateError:
        return None
    try:
        data = json.loads(packet_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("collection_complete") is not True:
        return None
    if data.get("run_id") != run_id:
        return None
    packet_ticker = data.get("ticker")
    if not isinstance(packet_ticker, str) or packet_ticker.upper() != resolve_ticker(company):
        return None
    return run_id


def _review_matches_company(root: Path, run_id: str, review: dict[str, Any], company: str) -> bool:
    """A readable packet object wins. Unreadable or non-object packets fall back to the review ticker."""
    packet = root / "research" / "tracker" / run_id / "packet.json"
    if packet.is_symlink():
        return False
    if packet.is_file():
        try:
            data = json.loads(packet.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        else:
            if isinstance(data, dict):
                raw = data.get("ticker")
                return isinstance(raw, str) and raw.strip().upper() == company
    return _recorded_company(review) == company


def _has_card_file(root: Path, item: dict[str, Any]) -> bool:
    if item.get("research_pending"):
        return False
    card_rel = item.get("card_json")
    if not isinstance(card_rel, str) or not card_rel.strip():
        run_id = item.get("run_id")
        if (
            isinstance(run_id, str)
            and run_id
            and item.get("material") != "no"
            and item.get("content_kind") != "failure_text"
        ):
            card_rel = f"research/tracker/{run_id}/card.json"
        else:
            return False
    try:
        resolved = ensure_relative(root, card_rel)
    except StateError:
        return False
    raw_path = root / card_rel
    return not raw_path.is_symlink() and not resolved.is_symlink() and resolved.is_file()


_ACTION_PRIORITY: dict[str, int] = {
    "commit_local": 3,
    "check_status": 2,
    "research": 1,
}


def _classify_run_action(root: Path, item: dict[str, Any]) -> str:
    if item.get("research_pending") is True:
        return "research"
    if item.get("material") == "no":
        return "commit_local"
    if item.get("content_kind") == "failure_text" or _has_card_file(root, item):
        return "check_status"
    return "research"


def unfinished_runs(workspace: Path | str, ticker: str = "MSFT") -> list[dict[str, Any]]:
    root = open_workspace(workspace)
    ticker = resolve_ticker(ticker)
    tracker = root / "research" / "tracker"
    if not tracker.is_dir():
        return []
    committed = _committed_ids(root)
    found: list[dict[str, Any]] = []
    for review_path in tracker.glob("*/review.json"):
        if review_path.is_symlink():
            continue
        run_id = review_path.parent.name
        if run_id in committed:
            continue
        try:
            review = json.loads(review_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(review, dict) and _review_matches_company(root, run_id, review, ticker):
            found.append(review)
    for packet_path in tracker.glob("*/packet.json"):
        run_id = packet_path.parent.name
        if run_id in committed or (packet_path.parent / "review.json").exists():
            continue
        if _safe_complete_packet(packet_path, ticker) is None:
            continue
        found.append(
            {
                "run_id": run_id,
                "research_pending": True,
                "packet_json": f"research/tracker/{run_id}/packet.json",
            }
        )
    found.sort(
        key=lambda item: (
            _ACTION_PRIORITY.get(_classify_run_action(root, item), 0),
            str(item.get("run_id") or ""),
        ),
        reverse=True,
    )
    for entry in found:
        action = _classify_run_action(root, entry)
        entry["action"] = action
        if action == "check_status":
            entry["content_kind"] = entry.get("content_kind") or "cards"
    return found


def _active_report_run_id(review: dict[str, Any]) -> str | None:
    rebuild = review.get("rebuild_report_run_id")
    if isinstance(rebuild, str) and rebuild.strip():
        return rebuild.strip()
    primary = review.get("report_run_id")
    if isinstance(primary, str) and primary.strip():
        return primary.strip()
    return None


def rebuild_report_run_id_for(report_run_id: str) -> str:
    """Return a deterministic new report_run_id for one regenerated card attempt."""
    cleaned = validate_run_id(report_run_id)
    suffix = "-rebuild"
    if cleaned.endswith(suffix):
        return cleaned
    base = cleaned[: 80 - len(suffix)]
    return f"{base}{suffix}"


def _same_report(review: dict[str, Any], report: dict[str, Any] | None) -> bool:
    if not isinstance(report, dict):
        return False
    expected = _active_report_run_id(review)
    actual = report.get("report_run_id")
    return isinstance(expected, str) and bool(expected) and actual == expected


def _delivery_sent(report: dict[str, Any] | None) -> bool:
    return (
        isinstance(report, dict)
        and report.get("ok") is True
        and report.get("delivery_confirmed") is True
        and report.get("status") == "sent"
    )


def _classify_error_fields(obj: dict[str, Any]) -> tuple[str, str]:
    """Inspect existing error fields on one report/target object.

    Only explicit card rejection evidence counts as ``permanent_rejection``:
    ``card_invalid``, ``card_limit_exceeded``, Feishu ``200621``, or error text
    containing ``parse card json err``. Platform error code and error text are
    inspected before generic ``error_code`` (such as ``unavailable``). All other
    failures stay ``retryable``.
    """
    status = str(obj.get("status") or "").strip().lower()
    if obj.get("uncertain") is True or status in {"pending", "unknown", "in_flight", "partial"}:
        return "retryable", status or "pending"

    generic_codes: list[str] = []
    for key in ("error_code", "code"):
        val = obj.get(key)
        if val is not None and not isinstance(val, bool):
            text = str(val).strip()
            if text:
                generic_codes.append(text)
    for c in generic_codes:
        if c.lower() in _UNCERTAIN_DELIVERY_CODES:
            return "retryable", c

    platform_codes: list[str] = []
    for key in ("platform_error_code", "feishu_code"):
        val = obj.get(key)
        if val is not None and not isinstance(val, bool):
            text = str(val).strip()
            if text:
                platform_codes.append(text)

    msg_fields: list[str] = []
    for key in ("error_message", "error", "message", "reason"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            msg_fields.append(val.strip())

    # 1. Inspect platform_error_code / feishu_code and raw error text first
    #    (gateway collapses Feishu 200621 into error_code="unavailable").
    rejection_parts: list[str] = []
    for pcode in platform_codes:
        if pcode.lower() in _PERMANENT_CARD_REJECTION_CODES or _PERMANENT_CARD_REJECTION_RE.search(pcode):
            rejection_parts.append(pcode)
    for msg in msg_fields:
        if _PERMANENT_CARD_REJECTION_RE.search(msg):
            rejection_parts.append(msg)
    if rejection_parts:
        return "permanent_rejection", " ".join(dict.fromkeys(rejection_parts))

    # 2. Inspect explicit card-rejection status / error_code / code.
    if status == "card_invalid":
        reason = " ".join(msg_fields) if msg_fields else "card_invalid"
        return "permanent_rejection", reason
    for c in generic_codes:
        if c.lower() in _PERMANENT_CARD_REJECTION_CODES:
            reason = " ".join([c, *msg_fields]) if msg_fields else c
            return "permanent_rejection", reason

    # 3. Everything else (unavailable, invalid_request, bare http_400, 230001,
    #    missing error details, connection/timeout errors) stays retryable.
    fallback_text = " ".join([*generic_codes, *platform_codes, *msg_fields])
    return "retryable", fallback_text


def classify_card_failure(report: dict[str, Any] | None) -> tuple[str, str]:
    """Classify a failed/unconfirmed card report using existing status error fields."""
    if not isinstance(report, dict):
        return "retryable", ""
    top_code = str(report.get("code") or "").strip().lower()
    if top_code == "execution_batch_conflict":
        return "retryable", "execution_batch_conflict"

    results = report.get("results")
    if isinstance(results, list) and results:
        perm_reasons: list[str] = []
        saw_failure = False
        for item in results:
            if not isinstance(item, dict):
                continue
            st = str(item.get("status") or "").strip().lower()
            if st == "sent":
                continue
            saw_failure = True
            kind, reason = _classify_error_fields(item)
            if kind != "permanent_rejection":
                return "retryable", reason
            if reason:
                perm_reasons.append(reason)
        if saw_failure and perm_reasons:
            return "permanent_rejection", "; ".join(dict.fromkeys(perm_reasons))
        if saw_failure:
            return "retryable", ""

    return _classify_error_fields(report)


def is_permanent_card_rejection(report: dict[str, Any] | None) -> bool:
    """True when status error fields show the card format/content itself was rejected."""
    kind, _ = classify_card_failure(report)
    return kind == "permanent_rejection"


def next_step(
    review: dict[str, Any],
    report: dict[str, Any] | None,
    *,
    committed: bool,
    card_present: bool | None = None,
    can_rebuild: bool = True,
) -> dict[str, Any]:
    """Map one saved review and one parsed automation_report object to the next local action.

    Card or failure confirmation requires report.report_run_id to equal the active
    report_run_id (rebuild_report_run_id if set, else report_run_id) and
    report.content_kind to be exactly that kind. not_automation_run is report.code.
    card_present False means the recorded card path is not a regular file yet.
    When a card send fails due to card format/content rejection (e.g. Feishu 200621
    or parse card json err), rebuild once with a new report_run_id; if rebuilding
    is impossible or the rebuilt card still fails non-retryably, record
    send_status=failed and commit material=yes locally so future runs continue.
    """
    decision: dict[str, Any] = {
        "action": "hold",
        "commit_material": None,
        "report_action": None,
        "seen_unchanged": True,
        "keep_card_bytes": True,
        "blocks_new_collect": True,
    }
    if committed:
        decision.update(action="done", seen_unchanged=False, blocks_new_collect=False)
        return decision
    if review.get("research_pending") is True and review.get("material") not in {"yes", "no"}:
        decision.update(action="continue_research")
        return decision
    material = review.get("material")
    if material == "no":
        decision.update(action="commit_material_no", commit_material="no", seen_unchanged=False)
        return decision
    if material != "yes":
        return decision
    if isinstance(report, dict) and report.get("code") == "not_automation_run":
        return decision
    if isinstance(report, dict) and report.get("code") == "execution_batch_conflict":
        return decision
    review_kind = review.get("content_kind")
    is_card_invalid_reply = isinstance(report, dict) and (
        report.get("code") in {"card_invalid", "card_limit_exceeded"}
        or report.get("status") == "card_invalid"
        or report.get("error_code") in {"card_invalid", "card_limit_exceeded"}
    )
    is_direct_submit_card_rejection = (
        is_card_invalid_reply
        and review_kind in (None, "cards")
        and isinstance(report, dict)
        and report.get("ok") is False
        and report.get("action") == "submit"
    )
    if isinstance(report, dict) and not _same_report(review, report):
        has_report_id = bool(str(report.get("report_run_id") or "").strip())
        if not (is_direct_submit_card_rejection and not has_report_id):
            return decision
    report_kind = report.get("content_kind") if isinstance(report, dict) else None
    # A saved failure_text is not a sent card, even when delivery_confirmed is true.
    if review_kind == "failure_text":
        if _delivery_sent(report) and report_kind == "failure_text":
            decision.update(action="failure_closed", blocks_new_collect=False)
            return decision
        if _delivery_sent(report) or (
            isinstance(report, dict)
            and report.get("found") is not False
            and report_kind not in (None, "failure_text")
        ):
            return decision
        decision.update(action="retry_failure_text", report_action="submit")
        return decision
    if _delivery_sent(report) and report_kind == "cards" and review_kind in (None, "cards"):
        decision.update(
            action="commit_material_yes",
            commit_material="yes",
            report_action="status",
            seen_unchanged=False,
        )
        return decision
    if _delivery_sent(report):
        return decision
    if review.get("card_json") and card_present is False:
        # A recorded path is not a card until the file exists. A local sent
        # flag still needs a status read and must not load the missing file.
        if review.get("send_status") == "sent" and not (
            isinstance(report, dict) and report.get("found") is False
        ):
            decision.update(action="status_only", report_action="status")
        else:
            decision.update(action="continue_research")
        return decision
    if isinstance(report, dict) and report.get("found") is False:
        if review.get("card_json") or review.get("rebuild_card_json"):
            decision.update(action="submit_cards", report_action="submit")
        else:
            decision.update(action="continue_research")
        return decision
    if (
        isinstance(report, dict)
        and report.get("found") is not False
        and report_kind != "cards"
        and not is_card_invalid_reply
    ):
        return decision
    failure_kind, failure_reason = classify_card_failure(report)
    already_rebuilt = bool(review.get("rebuild_report_run_id"))
    if isinstance(report, dict) and review_kind in (None, "cards") and failure_kind == "permanent_rejection":
        if not already_rebuilt and can_rebuild:
            primary_id = str(review.get("report_run_id") or "")
            decision.update(
                action="rebuild_and_resubmit_cards",
                report_action="submit",
                keep_card_bytes=False,
                rejection_reason=failure_reason,
                rebuild_report_run_id=rebuild_report_run_id_for(primary_id),
            )
            return decision
        decision.update(
            action="commit_undelivered_material_yes",
            commit_material="yes",
            report_action=None,
            seen_unchanged=False,
            blocks_new_collect=False,
            send_status="failed",
            rejection_reason=failure_reason,
        )
        return decision
    if review.get("send_status") == "sent":
        decision.update(action="status_only", report_action="status")
        return decision
    if (review.get("card_json") or review.get("rebuild_card_json")) and (
        report_kind == "cards"
        or review.get("send_status") in {"pending", "unknown", "failed"}
        or (isinstance(report, dict) and (report.get("ok") is True or report.get("created") is True))
    ):
        if isinstance(report, dict):
            decision.update(action="retry_same_cards", report_action="submit")
        else:
            decision.update(action="submit_cards", report_action="submit")
        return decision
    if review.get("card_json") or review.get("rebuild_card_json"):
        decision.update(action="submit_cards", report_action="submit")
        return decision
    decision.update(action="continue_research")
    return decision


def _emit(payload: dict[str, Any], code: int) -> int:
    json.dump(payload, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="多空日跟踪的本地研究状态")
    sub = parser.add_subparsers(dest="cmd", required=True)

    review = sub.add_parser("save-review")
    review.add_argument("--ticker", required=True)
    review.add_argument("--workspace-dir", required=True)
    review.add_argument("--run-id", required=True)
    review.add_argument("--material", required=True)
    review.add_argument("--summary", required=True)
    review.add_argument("--report-run-id", required=True)
    review.add_argument("--send-status", required=True)
    review.add_argument("--card-json")
    review.add_argument("--thesis-path", default=THESIS_REL)
    review.add_argument("--thesis-sha256")
    review.add_argument("--content-kind")
    review.add_argument("--send-error")
    review.add_argument("--rebuild-report-run-id")
    review.add_argument("--rebuild-card-json")

    opened = sub.add_parser("open-runs")
    opened.add_argument("--ticker", required=True)
    opened.add_argument("--workspace-dir", required=True)

    rules = sub.add_parser("rules-path")
    rules.add_argument("--ticker", required=True)
    rules.add_argument("--workspace-dir", required=True)

    pool = sub.add_parser("x-pool")
    pool_cmd = pool.add_subparsers(dest="pool_cmd", required=True)
    add = pool_cmd.add_parser("add")
    remove = pool_cmd.add_parser("remove")
    for command in (add, remove):
        command.add_argument("--ticker", required=True)
        command.add_argument("--workspace-dir", required=True)
        command.add_argument("--run-id", required=True)
        command.add_argument("--handle", required=True)
        command.add_argument("--reason", required=True)
    add.add_argument("--tickers", required=True)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "save-review":
            result = save_review(
                args.workspace_dir,
                args.run_id,
                material=args.material,
                summary=args.summary,
                report_run_id=args.report_run_id,
                send_status=args.send_status,
                card_json=args.card_json,
                thesis_path=args.thesis_path,
                thesis_sha256=args.thesis_sha256,
                content_kind=args.content_kind,
                ticker=args.ticker,
                send_error=args.send_error,
                rebuild_report_run_id=args.rebuild_report_run_id,
                rebuild_card_json=args.rebuild_card_json,
            )
        elif args.cmd == "open-runs":
            ws_root = open_workspace(args.workspace_dir)
            chosen_ticker = resolve_ticker(args.ticker)
            runs = unfinished_runs(ws_root, chosen_ticker)
            result = {
                "ok": True,
                "runs": runs,
            }
        elif args.cmd == "rules-path":
            ws_root = open_workspace(args.workspace_dir)
            chosen_ticker = resolve_ticker(args.ticker)
            rules_file, rules_source = resolve_rules_path(chosen_ticker, workspace=ws_root)
            result = {
                "ok": True,
                "ticker": chosen_ticker,
                "rules_path": str(rules_file),
                "rules_source": rules_source,
            }
        elif args.pool_cmd == "add":
            result = add_author(
                args.workspace_dir,
                args.run_id,
                args.handle,
                args.tickers,
                args.reason,
                ticker=args.ticker,
            )
        else:
            result = remove_author(
                args.workspace_dir,
                args.run_id,
                args.handle,
                args.reason,
                ticker=args.ticker,
            )
    except StateError as exc:
        return _emit({"ok": False, "status": exc.status, "error": exc.message}, 2)
    return _emit(result, 0)


if __name__ == "__main__":
    sys.exit(main())
