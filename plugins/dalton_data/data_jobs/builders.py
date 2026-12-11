"""Everflow data-task message builders and post-send writebacks.

Core's ``src/dalton/data_jobs/batch3_messages.py`` loads this file by path when it
exists beside the task manifest and merges ``MESSAGE_BUILDERS`` and
``DELIVERY_WRITEBACKS`` into its own tables. Standalone Core releases strip
``plugins/dalton_data`` (``scripts/standalone/release_exclusions.py``).
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import re
import time
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from src.dalton.channels.feishu.cards import (
    FeishuCardError,
    extract_markdown_h1_title,
    is_feishu_card_within_envelope,
    markdown_to_card_chunks,
    markdown_to_card_elements,
)
from src.dalton.data_jobs.batch3_messages import (
    SUPPRESS_OUTBOX,
    _adjust_plain_discord,
    _atomic_write_bytes,
    _contained,
    _read_json_file,
    _snapshot_sha256,
    _SuppressOutbox,
    _target_spec,
    _workspace_root,
    _writeback_snapshot_dir,
)
from src.dalton.data_jobs.manifest import DEFAULT_WORKSPACE_DIR, DataTaskManifestEntry
from src.dalton.data_jobs.notification_payloads import (
    MARKDOWN_LOCAL_IMAGE_RE,
    DataTaskArtifactError,
    DataTaskNotificationError,
    DataTaskNotificationPrepError,
    _atomic_write_snapshot_file,
    _card_contains_raw_img_marker,
    _collect_card_img_placeholders,
    _detect_validated_image_mime,
    _normalize_strict_relative_parts,
    _safe_read_contained_regular_file,
    is_feishu_cards_outbox,
)

logger = logging.getLogger(__name__)

FDE_WEEKLY_FAILURE_PREFIX = "⚠️ FDE 周报生成失败（"

CONTAINER_WORKSPACE_PREFIX = DEFAULT_WORKSPACE_DIR

T27_EXPECTED_CHARTS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("cn", "cn_latest.png", ("中国", "a股")),
    ("kr", "kr_latest.png", ("韩国", "kospi")),
    ("jp", "jp_latest.png", ("日本", "日经")),
    ("tw", "tw_latest.png", ("台湾", "加权")),
)

_ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_HKT = ZoneInfo("Asia/Hong_Kong")

# Same stop-words and title signature as scripts/semi_rescue_alert.py. Writeback
# must keep a "main" placement when the script would, so the next run does not
# treat an already-shown story as new.
_NEWS_STOP = set(
    "the a an and or of to in on for with as at by from is are be its it this that after over into amid "
    "says said say new will could may can than more up down how why what who".split()
)


def fde_weekly_failure_text(date_iso: str, err_tail: str) -> str:
    """The stdout ``fde_hiring_weekly_report.sh`` prints on failure.

    ``echo`` adds one newline after the header. ``tail -15`` then prints the
    error file's own bytes, including its trailing newline when the file has one.
    """
    return f"{FDE_WEEKLY_FAILURE_PREFIX}{date_iso}），最后 15 行错误：\n{err_tail}"


def _news_toks(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (title or "").lower()) if len(w) > 2 and w not in _NEWS_STOP}


def _near_dup(left: str, right: str, th: float = 0.6) -> bool:
    words_a, words_b = _news_toks(left), _news_toks(right)
    return bool(words_a and words_b) and len(words_a & words_b) / min(len(words_a), len(words_b)) >= th


def _news_same_event(left: str, right: str) -> bool:
    """Match ``semi_rescue_alert._news_same_event``: number or direction changes are a new story."""
    left_l, right_l = left.lower(), right.lower()

    def signature(text: str) -> tuple[Any, ...]:
        return (
            tuple(re.findall(r"\d+(?:\.\d+)?", text)),
            bool(re.search(r"\b(?:cut\w*|fall\w*|fell|lower\w*|drop\w*|cancel\w*|delay\w*)\b", text)),
            bool(re.search(r"\b(?:rais\w*|ris\w*|rose|boost\w*|increas\w*)\b", text)),
            bool(re.search(r"\b(?:end\w*|clear\w*|resolv\w*|no evidence|no reason)\b", text)),
        )

    return signature(left_l) == signature(right_l) and _near_dup(left_l, right_l, th=0.8)


def _md_us_day(value: Any) -> str:
    """``semi_rescue_alert.md``: month/day with no zero padding."""
    if isinstance(value, datetime):
        day = value.date()
    elif isinstance(value, date):
        day = value
    else:
        day = datetime.fromisoformat(str(value)[:10]).date()
    return f"{day.month}/{day.day}"


def _build_fde_weekly(
    entry: DataTaskManifestEntry,
    payload: dict[str, Any] | None,
    stdout_text: str,
    *,
    config_workspace_dir: Path | None,
    **_: Any,
) -> dict[str, Any] | _SuppressOutbox | None:
    channel, env_key = _target_spec(entry)
    adjusted = _adjust_plain_discord(
        payload,
        stdout_text,
        job_key=entry.job_key,
        target_env_key=env_key,
        workspace_dir=config_workspace_dir,
        suppress_no_reply=False,
        channel=channel,
    )
    if adjusted is SUPPRESS_OUTBOX or not isinstance(adjusted, dict):
        return adjusted
    text = str(adjusted.get("text") or "")
    if text.startswith(FDE_WEEKLY_FAILURE_PREFIX):
        adjusted["notify_on_failure"] = True
    return adjusted


def _build_semi_rescue(
    entry: DataTaskManifestEntry,
    payload: dict[str, Any] | None,
    stdout_text: str,
    *,
    workspace_dir: Path | None,
    run_artifacts_dir: Path | None,
    **_: Any,
) -> dict[str, Any] | _SuppressOutbox | None:
    return _adjust_semi_rescue(
        entry.job_key,
        payload,
        workspace_dir=workspace_dir,
        run_artifacts_dir=run_artifacts_dir,
    )


def _semi_rescue_subtitle(cfg: Mapping[str, Any], snap: Mapping[str, Any], layout: str) -> str:
    generated_hkt = str(snap.get("generated_hkt") or "")
    last_day = _md_us_day(snap.get("last_day"))
    if layout == "compact":
        return f"{generated_hkt} 香港｜美股截至 {last_day} 收盘"
    verdict = snap.get("verdict") if isinstance(snap.get("verdict"), Mapping) else {}
    generated_ts = snap.get("generated_ts")
    if isinstance(generated_ts, (int, float)) and not isinstance(generated_ts, bool):
        full_ts = datetime.fromtimestamp(float(generated_ts), _HKT).strftime("%Y-%m-%d %H:%M")
    else:
        full_ts = generated_hkt
    manual = cfg.get("manual_items") or []
    manual_n = len(manual) if isinstance(manual, list) else 0
    auto_n = int(verdict.get("g") or 0) + int(verdict.get("y") or 0) + int(verdict.get("r") or 0)
    return f"{full_ts} 香港时间｜美股截至 {last_day} 收盘｜自动指标 {auto_n} 项 + 人工 {manual_n} 项"


def _stage_card_images(
    card: dict[str, Any],
    *,
    workspace: Path,
    run_dir: Path,
    card_idx: int = 0,
) -> list[dict[str, Any]]:
    """Copy ``__img__`` files into the run directory. A missing chart fails the run."""
    placeholders: list[str] = []
    seen_placeholders: set[str] = set()

    def walk(elements: list[Any]) -> None:
        for el in elements:
            if not isinstance(el, dict):
                continue
            if el.get("tag") == "__img__" and el.get("path"):
                path_str = str(el["path"])
                if path_str not in seen_placeholders:
                    seen_placeholders.add(path_str)
                    placeholders.append(path_str)
            nested = el.get("elements")
            if el.get("tag") == "collapsible_panel" and isinstance(nested, list):
                walk(nested)

    body = card.get("body")
    if isinstance(body, dict) and isinstance(body.get("elements"), list):
        walk(body["elements"])

    images: list[dict[str, Any]] = []
    for img_idx, placeholder in enumerate(placeholders):
        src = _contained(workspace, placeholder, must_exist=True)
        if src.is_symlink() or not src.is_file() or src.stat().st_size <= 0:
            raise DataTaskNotificationPrepError(f"卡片图片不存在或为空：{placeholder}")
        raw_ext = src.suffix.lower()
        ext = raw_ext if raw_ext in _ALLOWED_IMAGE_EXTS else ".png"
        rel = f"images/card_{card_idx}_img_{img_idx}{ext}"
        dest = run_dir / rel
        if dest.is_symlink():
            raise DataTaskNotificationPrepError(f"运行目录图片路径是软链接：{rel}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = src.read_bytes()
        if not data:
            raise DataTaskNotificationPrepError(f"卡片图片为空：{placeholder}")
        _atomic_write_bytes(dest, data)
        images.append(
            {
                "placeholder": placeholder,
                "path": rel,
                "filename": src.name,
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return images


def _adjust_semi_rescue(
    job_key: str,
    payload: dict[str, Any] | None,
    *,
    workspace_dir: Path | None,
    run_artifacts_dir: Path | None,
) -> dict[str, Any] | _SuppressOutbox | None:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("feishu_cards"), list):
        return None
    status = str(payload.get("status") or "")
    if status != "generated":
        return SUPPRESS_OUTBOX
    if workspace_dir is None or run_artifacts_dir is None:
        raise DataTaskNotificationPrepError("半导体救场卡片缺少 workspace，不能在发送前组装")
    workspace = _workspace_root(Path(workspace_dir))
    run_dir = Path(run_artifacts_dir)
    raw_dir = str(payload.get("dir") or "").strip()
    if not raw_dir:
        raise DataTaskNotificationPrepError("半导体救场输出缺少 dir")
    out_dir = _contained(workspace, raw_dir)
    if out_dir.is_symlink() or not out_dir.is_dir():
        raise DataTaskNotificationPrepError(f"半导体救场目录不可用：{raw_dir}")
    card_md_path = out_dir / "card.md"
    snap_path = out_dir / "snapshot.json"
    if card_md_path.is_symlink() or not card_md_path.is_file():
        raise DataTaskNotificationPrepError("半导体救场缺少 card.md")
    if snap_path.is_symlink() or not snap_path.is_file():
        raise DataTaskNotificationPrepError("半导体救场缺少 snapshot.json")
    cfg_path = _contained(workspace, "config/semi_rescue_alert.json", must_exist=True)
    cfg = _read_json_file(cfg_path)
    snap = _read_json_file(snap_path)
    if not isinstance(cfg, dict) or not isinstance(snap, dict):
        raise DataTaskNotificationPrepError("半导体救场配置或快照不是对象")
    for required in ("title", "chat_id"):
        if not str(cfg.get(required) or "").strip():
            raise DataTaskNotificationPrepError(f"半导体救场配置缺少 {required}")
    verdict = snap.get("verdict")
    if not isinstance(verdict, dict) or not verdict.get("text") or not verdict.get("emoji"):
        raise DataTaskNotificationPrepError("半导体救场快照缺少结论")
    slot = str(snap.get("slot") or payload.get("slot") or "")
    if slot not in ("am", "pm"):
        raise DataTaskNotificationPrepError(f"半导体救场 slot 无法识别：{slot}")
    layout = str(cfg.get("layout") or "compact")
    slot_cn = "早报" if slot == "am" else "晚报"
    title = f"{cfg['title']}{slot_cn}｜{verdict['emoji']} {verdict['text']}"
    subtitle = _semi_rescue_subtitle(cfg, snap, layout)
    markdown = card_md_path.read_text(encoding="utf-8")
    card = markdown_to_card_elements(
        markdown,
        title,
        subtitle,
        header_template=str(verdict.get("template") or "indigo"),
        tag="半导体",
        tag_color="indigo",
    )
    if is_feishu_card_within_envelope(card):
        cards = [card]
    else:
        try:
            cards = markdown_to_card_chunks(
                markdown,
                title,
                subtitle,
                header_template=str(verdict.get("template") or "indigo"),
                tag="半导体",
                tag_color="indigo",
            )
        except FeishuCardError as exc:
            raise DataTaskNotificationError(str(exc), code=exc.code) from exc
    feishu_cards: list[dict[str, Any]] = []
    for idx, c in enumerate(cards):
        card_images = _stage_card_images(
            c,
            workspace=workspace,
            run_dir=run_dir,
            card_idx=idx,
        )
        feishu_cards.append(
            {
                "card": c,
                "images": card_images,
                "chat_id": str(cfg["chat_id"]),
            }
        )
    try:
        rel_dir = out_dir.resolve(strict=True).relative_to(workspace).as_posix()
    except ValueError as exc:
        raise DataTaskNotificationPrepError("半导体救场目录越出 workspace") from exc
    return {
        "job_key": job_key,
        "channel": "feishu",
        "chat_id": str(cfg["chat_id"]),
        "feishu_cards": feishu_cards,
        "delivery_writeback": {
            "kind": "semi_rescue_alert",
            "dir": rel_dir,
            "slot": slot,
        },
    }


def _openclaw_json_bytes(value: Any) -> bytes:
    """Match OpenClaw ``write_json``: indent 2, ``ensure_ascii=False``, no trailing newline, ``default=str``."""
    return json.dumps(value, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def _capture_semi_snapshot(
    _payload: Mapping[str, Any], spec: dict[str, Any], workspace: Path, snap_dir: Path
) -> None:
    raw_dir = str(spec.get("dir") or "").strip()
    if not raw_dir:
        raise ValueError("semi-rescue 写回缺少 dir")
    out_dir = _contained(workspace, raw_dir)
    snap_path = out_dir / "snapshot.json"
    if snap_path.is_symlink() or not snap_path.is_file():
        raise ValueError("semi-rescue snapshot.json 不存在")
    snap_bytes = snap_path.read_bytes()
    snap = json.loads(snap_bytes.decode("utf-8"))
    if not isinstance(snap, dict):
        raise ValueError("semi-rescue snapshot.json 不是对象")
    news_path = out_dir / "news.json"
    if news_path.is_symlink():
        raise ValueError("拒绝读取软链接 news.json")
    if news_path.is_file():
        news_bytes = news_path.read_bytes()
    else:
        news_bytes = b"{}"
    line = _history_line(_semi_history_record(snap))
    _atomic_write_bytes(snap_dir / "snapshot.json", snap_bytes)
    _atomic_write_bytes(snap_dir / "history_line.txt", line.encode("utf-8"))
    _atomic_write_bytes(snap_dir / "news.json", news_bytes)
    spec["snapshot_rel"] = "writeback/snapshot.json"
    spec["snapshot_sha256"] = _snapshot_sha256(snap_bytes)


def _semi_history_record(snap: Mapping[str, Any]) -> dict[str, Any]:
    indicators = snap.get("indicators")
    status_map: dict[str, Any] = {}
    if isinstance(indicators, list):
        for item in indicators:
            if isinstance(item, dict) and item.get("id") is not None:
                status_map[str(item["id"])] = item.get("status")
    return {
        "t": snap.get("generated_hkt"),
        "slot": snap.get("slot"),
        "verdict": snap.get("verdict"),
        "status": status_map,
    }


def _history_line(record: Mapping[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=False, default=str) + "\n"


def _pinned_news_ts(snap_dir: Path) -> float:
    """Pin ``ts`` before mutating shared files so a retry of this run stays identical."""
    marker = snap_dir / "news_ts.txt"
    if marker.is_symlink():
        raise ValueError("拒绝读取软链接 news_ts.txt")
    if marker.is_file():
        return float(marker.read_text(encoding="utf-8").strip())
    now = time.time()
    _atomic_write_bytes(marker, str(now).encode("utf-8"))
    return now


def _write_semi_rescue_state(
    workspace: Path,
    spec: Mapping[str, Any],
    run_artifacts_dir: Path | None,
) -> None:
    snap_dir = _writeback_snapshot_dir(run_artifacts_dir)
    snap_path = snap_dir / "snapshot.json"
    line_path = snap_dir / "history_line.txt"
    news_path = snap_dir / "news.json"
    for required in (snap_path, line_path, news_path):
        if required.is_symlink() or not required.is_file():
            raise ValueError(f"semi-rescue 写回快照缺少 {required.name}")
    snap_bytes = snap_path.read_bytes()
    state_dir = _contained(workspace, "state/semi-rescue-alert")
    if state_dir.exists() and (state_dir.is_symlink() or not state_dir.is_dir()):
        raise ValueError("semi-rescue 状态目录非法")
    state_dir.mkdir(parents=True, exist_ok=True)
    if _semi_writeback_blocked_by_newer_run(state_dir, spec):
        return
    now = _pinned_news_ts(snap_dir)

    last_path = state_dir / "last.json"
    if last_path.is_symlink():
        raise ValueError("拒绝写入软链接 last.json")
    if not last_path.is_file() or last_path.read_bytes() != snap_bytes:
        _atomic_write_bytes(last_path, snap_bytes)

    news = json.loads(news_path.read_text(encoding="utf-8"))
    if isinstance(news, dict) and news:
        _update_news_seen(state_dir / "news_seen.json", news, now=now)

    line = line_path.read_text(encoding="utf-8")
    if not line.endswith("\n"):
        line += "\n"
    history_path = state_dir / "history.jsonl"
    if history_path.is_symlink():
        raise ValueError("拒绝写入软链接 history.jsonl")
    existing = history_path.read_text(encoding="utf-8") if history_path.is_file() else ""
    if line not in existing.splitlines(keepends=True):
        _atomic_write_bytes(history_path, (existing + line).encode("utf-8"))
    _record_semi_writeback_order(state_dir, spec)


def _started_at_value(value: Any) -> datetime | None:
    """Parse a data-task ``started_at`` into a timezone-aware datetime."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _semi_writeback_blocked_by_newer_run(state_dir: Path, spec: Mapping[str, Any]) -> bool:
    """True when a newer run already wrote the shared semi-rescue files.

    Order is ``dalton_data_task_runs.started_at``, stored on the writeback
    spec at capture and on ``writeback_order.json`` after a successful write.
    A retry of the same run (equal ``started_at``) is not blocked. Returning
    true skips the write so the caller can mark the attempt finished.
    """
    marker = state_dir / "writeback_order.json"
    if marker.is_symlink():
        raise ValueError("拒绝读取软链接 writeback_order.json")
    if not marker.is_file():
        return False
    raw = _read_json_file(marker)
    recorded_text = raw.get("started_at") if isinstance(raw, dict) else None
    recorded = _started_at_value(recorded_text)
    if recorded is None:
        raise ValueError("semi-rescue writeback_order.json 无法比较运行顺序")
    current = _started_at_value(spec.get("run_started_at"))
    if current is not None and current >= recorded:
        return False
    logger.warning(
        "semi-rescue writeback skipped; shared state was written by a newer run "
        "(this started_at=%s, recorded started_at=%s)",
        spec.get("run_started_at"),
        recorded_text,
    )
    return True


def _record_semi_writeback_order(state_dir: Path, spec: Mapping[str, Any]) -> None:
    started = spec.get("run_started_at")
    if not isinstance(started, str) or not started.strip():
        return
    if _started_at_value(started) is None:
        return
    body = json.dumps(
        {"started_at": started.strip(), "run_id": str(spec.get("run_id") or "")},
        ensure_ascii=False,
    ).encode("utf-8")
    _atomic_write_bytes(state_dir / "writeback_order.json", body)


def _match_published(topics: list[Any], topic_id: str, title: str, link: str) -> tuple[str, str]:
    """Recover ``published`` and ``source`` from topic items. Empty when the file has neither."""
    best: tuple[int, Mapping[str, Any]] | None = None
    for topic in topics:
        if not isinstance(topic, dict):
            continue
        for item in topic.get("items") or []:
            if not isinstance(item, dict):
                continue
            score = 0
            if str(topic.get("id") or "") == topic_id:
                score += 4
            if link and str(item.get("link") or "") == link:
                score += 2
            if str(item.get("title") or "") == title:
                score += 1
            if score <= 0:
                continue
            if best is None or score > best[0]:
                best = (score, item)
    if best is None:
        return "", ""
    item = best[1]
    published = item.get("ts")
    if not isinstance(published, str):
        published = ""
    source = item.get("source")
    if not isinstance(source, str):
        source = ""
    return published, source


def _update_news_seen(path: Path, news: Mapping[str, Any], *, now: float) -> None:
    """Match ``news_seen_update``: every new successful send refreshes ``ts``.

    ``now`` is pinned in this run's snapshot directory, so a retry of the same
    confirm rewrites the same bytes and does not refresh ``ts`` again.
    """
    if path.is_symlink():
        raise ValueError("拒绝写入软链接 news_seen.json")
    seen: dict[str, Any] = {}
    if path.is_file():
        loaded = _read_json_file(path)
        if isinstance(loaded, dict):
            seen = dict(loaded)
    selection = news.get("selection") if isinstance(news.get("selection"), list) else []
    topics = news.get("topics") if isinstance(news.get("topics"), list) else []
    changed = False
    for raw in selection:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "")
        link = str(raw.get("link") or "")
        key = f"gn:{link or title}"
        placement = str(raw.get("placement") or "fold")
        previous = seen.get(key)
        if (
            isinstance(previous, dict)
            and previous.get("placement", "main") == "main"
            and _news_same_event(title, str(previous.get("t") or ""))
        ):
            placement = "main"
        published, source = _match_published(topics, str(raw.get("topic") or ""), title, link)
        record = {
            "t": title,
            "ts": now,
            "placement": placement,
            "topic": raw.get("topic"),
            "published": published,
            "source": source,
            "link": link,
            "importance": raw.get("importance", 0),
        }
        if previous != record:
            seen[key] = record
            changed = True
    for topic in topics:
        if not isinstance(topic, dict):
            continue
        for mail in topic.get("mail") or []:
            if not isinstance(mail, dict) or not mail.get("key"):
                continue
            mail_key = str(mail["key"])
            record = {"t": str(mail.get("text") or "")[:80], "ts": now}
            if seen.get(mail_key) != record:
                seen[mail_key] = record
                changed = True
    pruned = {k: v for k, v in seen.items() if isinstance(v, dict) and now - float(v.get("ts") or 0) < 7 * 86400}
    if pruned.keys() != seen.keys():
        changed = True
        seen = pruned
    if not changed:
        return
    _atomic_write_bytes(path, _openclaw_json_bytes(seen))


def _discord_target_from_mirror(raw: Mapping[str, Any]) -> str | None:
    channel = str(raw.get("channel") or "").strip().lower()
    target = str(raw.get("target") or "").strip()
    if channel != "discord" or not target:
        return None
    if target.startswith("discord:"):
        return target
    if target.startswith("user:") or target.startswith("channel:"):
        return f"discord:{target}"
    return None


def _load_eve_tracking_mirror(workspace: Path):
    script = Path(workspace) / "scripts" / "eve_tracking_mirror.py"
    if script.is_symlink() or not script.is_file():
        return None
    spec = importlib.util.spec_from_file_location("dalton_eve_tracking_mirror", script)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _snapshot_mirror_images(workspace: Path, snap_dir: Path, image_paths: Any) -> list[dict[str, Any]]:
    saved: list[dict[str, Any]] = []
    if not isinstance(image_paths, list):
        return saved
    for raw in image_paths:
        try:
            src = _contained(workspace, str(raw), must_exist=True)
        except ValueError:
            continue
        if src.is_symlink() or not src.is_file():
            continue
        data = src.read_bytes()
        if not data:
            continue
        filename = f"{len(saved)}-{src.name}"
        _atomic_write_bytes(snap_dir / "media" / filename, data)
        saved.append(
            {
                "filename": src.name,
                "rel": f"writeback/media/{filename}",
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return saved


def _capture_etf_mirror(
    payload: Mapping[str, Any],
    spec: dict[str, Any],
    workspace: Path,
    snap_dir: Path,
) -> None:
    """Snapshot Discord text. A missing helper or a declined mirror does not raise."""
    card: dict[str, Any] | None = None
    cards = payload.get("feishu_cards")
    if isinstance(cards, list) and cards and isinstance(cards[0], Mapping):
        raw_card = cards[0].get("card")
        if isinstance(raw_card, Mapping):
            card = dict(raw_card)
    module = _load_eve_tracking_mirror(workspace)
    skipped = True
    messages: list[str] = []
    targets: list[str] = []
    images: list[dict[str, Any]] = []
    if module is None:
        logger.warning("ETF Discord mirror helper is missing; Feishu card will still be sent")
    elif card is None:
        logger.warning("ETF Discord mirror has no card to copy; Feishu card will still be sent")
    else:
        try:
            config = module.load_config()
            chat_id = str(spec.get("chat_id") or "")
            receive_id_type = str(spec.get("receive_id_type") or "chat_id")
            if module.should_mirror(chat_id, receive_id_type, config):
                text, image_paths = module.card_to_text(card)
                messages = [str(item) for item in module.chunk(text) if str(item)]
                for raw_target in config.get("targets") or []:
                    if not isinstance(raw_target, Mapping):
                        continue
                    mapped = _discord_target_from_mirror(raw_target)
                    if mapped and mapped not in targets:
                        targets.append(mapped)
                images = _snapshot_mirror_images(workspace, snap_dir, image_paths)
                skipped = False
        except Exception as exc:
            logger.warning("ETF Discord mirror snapshot skipped: %s", exc)
            skipped = True
            messages = []
            targets = []
            images = []
    record = {"skipped": skipped, "messages": messages, "targets": targets, "images": images}
    _atomic_write_bytes(
        snap_dir / "etf_mirror.json",
        json.dumps(record, ensure_ascii=False).encode("utf-8"),
    )
    spec["mirror_skipped"] = skipped
    spec["targets"] = targets
    spec["snapshot_rel"] = "writeback/etf_mirror.json"



def _etf_mirror_targets(
    _workspace: Path, _spec: Mapping[str, Any], run_artifacts_dir: Path | None
) -> list[str]:
    snap_dir = _writeback_snapshot_dir(run_artifacts_dir)
    raw = _read_json_file(snap_dir / "etf_mirror.json")
    if not isinstance(raw, dict):
        raise ValueError("ETF Discord 快照不是对象")
    if raw.get("skipped") is True:
        return []
    targets = raw.get("targets")
    if not isinstance(targets, list):
        raise ValueError("ETF Discord 快照缺少目标")
    cleaned: list[str] = []
    for item in targets:
        text = str(item or "").strip()
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned


def _resolve_t27_workspace_rel_chart_path(
    raw_marker_path: str, workspace_dir: Path
) -> str:
    cleaned = str(raw_marker_path or "").strip()
    if not cleaned:
        raise DataTaskNotificationPrepError("Empty IMG: marker path in T27 report")
    if "://" in cleaned or cleaned.startswith(("http:", "https:", "file:", "data:")):
        raise DataTaskNotificationPrepError(
            "URL markers are not allowed in T27 report",
            code="url_rejected",
        )

    ws_posix = workspace_dir.as_posix().rstrip("/")
    candidates_to_strip = [CONTAINER_WORKSPACE_PREFIX]
    if ws_posix and ws_posix not in candidates_to_strip:
        candidates_to_strip.append(ws_posix)

    rel_candidate = cleaned
    for prefix in candidates_to_strip:
        prefix_slash = f"{prefix}/"
        if cleaned.startswith(prefix_slash):
            rel_candidate = cleaned[len(prefix_slash) :]
            break

    if rel_candidate.startswith("/"):
        raise DataTaskNotificationPrepError(
            f"T27 chart path escapes workspace root: {cleaned!r}",
            code="path_traversal",
        )

    parts = _normalize_strict_relative_parts(rel_candidate)
    return "/".join(parts)


def prepare_t27_run_outbox(
    markdown_text: str,
    *,
    workspace_dir: Path,
    run_artifacts_dir: Path,
    redactor: Any | None = None,
) -> dict[str, Any]:
    """Render ``asia-leverage-crossview-daily`` Markdown into Card 2.0 and snapshot all 4 charts.

    Enforces the plugin-specific four-chart check, CN->KR->JP->TW section order,
    and per-run image snapshotting (separate from core's ``is_feishu_cards_outbox``
    shape check). Redacts Markdown at entry before rendering when ``redactor`` is supplied.
    """
    effective_md = (
        redactor.redact_text(markdown_text)
        if redactor is not None
        else str(markdown_text or "")
    )
    if not effective_md.strip():
        raise DataTaskNotificationPrepError("T27 Markdown output is empty")

    if MARKDOWN_LOCAL_IMAGE_RE.search(effective_md):
        raise DataTaskNotificationPrepError(
            "Local Markdown image links are forbidden in T27 output",
            code="local_markdown_image_forbidden",
        )

    # Parse sections in order and verify CN -> KR -> JP -> TW each carry their chart marker.
    sections: list[tuple[str | None, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    for raw_line in effective_md.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("## "):
            if current_heading is not None or current_lines:
                sections.append((current_heading, current_lines))
            current_heading = stripped[3:].strip()
            current_lines = []
        else:
            current_lines.append(raw_line)
    if current_heading is not None or current_lines:
        sections.append((current_heading, current_lines))

    all_img_markers: list[tuple[int, str]] = []
    for sec_idx, (_heading, sec_lines) in enumerate(sections):
        for ln in sec_lines:
            s_ln = ln.strip()
            if s_ln.startswith("IMG:"):
                all_img_markers.append((sec_idx, s_ln[4:].strip()))

    if len(all_img_markers) != len(T27_EXPECTED_CHARTS):
        raise DataTaskNotificationPrepError(
            f"T27 requires exactly {len(T27_EXPECTED_CHARTS)} IMG: chart markers, found {len(all_img_markers)}"
        )

    prev_sec_idx = -1
    snapshot_entries: list[dict[str, Any]] = []
    marker_replacements: dict[int, tuple[str, str]] = {}

    for expected_idx, (
        market_code,
        expected_filename,
        heading_keywords,
    ) in enumerate(T27_EXPECTED_CHARTS):
        sec_idx, raw_marker_path = all_img_markers[expected_idx]
        if sec_idx <= prev_sec_idx:
            raise DataTaskNotificationPrepError(
                f"T27 chart marker {expected_filename} is not placed in its own ordered market section"
            )
        sec_heading = (sections[sec_idx][0] or "").lower()
        if not any(kw in sec_heading for kw in heading_keywords):
            raise DataTaskNotificationPrepError(
                f"T27 section {sections[sec_idx][0]!r} does not match expected {market_code.upper()} market order"
            )
        prev_sec_idx = sec_idx

        rel_chart_path = _resolve_t27_workspace_rel_chart_path(
            raw_marker_path, workspace_dir
        )
        actual_basename = PurePosixPath(rel_chart_path).name
        if actual_basename != expected_filename:
            raise DataTaskNotificationPrepError(
                f"T27 expected chart {expected_filename} for {market_code.upper()}, got {actual_basename!r}"
            )

        try:
            chart_bytes = _safe_read_contained_regular_file(
                workspace_dir,
                rel_chart_path,
                reject_base_symlink=False,
            )
        except DataTaskArtifactError as exc:
            raise DataTaskNotificationPrepError(
                f"T27 required chart {expected_filename} failed validation: {exc}",
                code=exc.code,
            ) from exc

        mime_type = _detect_validated_image_mime(chart_bytes, expected_filename)
        digest = hashlib.sha256(chart_bytes).hexdigest()
        run_rel_dest = f"images/t27_{expected_idx}_{expected_filename}"
        _atomic_write_snapshot_file(run_artifacts_dir, run_rel_dest, chart_bytes)

        artifact_id = f"card0-img{expected_idx}"
        marker_replacements[expected_idx] = (raw_marker_path, run_rel_dest)
        snapshot_entries.append(
            {
                "artifact_id": artifact_id,
                "placeholder": run_rel_dest,
                "path": run_rel_dest,
                "filename": expected_filename,
                "mime_type": mime_type,
                "size_bytes": len(chart_bytes),
                "sha256": digest,
            }
        )

    # Rewrite IMG: lines in exact occurrence order so local host paths never enter card JSON.
    rewritten_lines: list[str] = []
    marker_cursor = 0
    for raw_line in effective_md.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("IMG:"):
            _, run_rel_dest = marker_replacements[marker_cursor]
            marker_cursor += 1
            rewritten_lines.append(f"IMG:{run_rel_dest}")
        else:
            rewritten_lines.append(raw_line)
    rewritten_md = "\n".join(rewritten_lines)

    title = extract_markdown_h1_title(effective_md, "亚洲四地杠杆/拥挤度监控")
    try:
        cards = markdown_to_card_chunks(markdown=rewritten_md, title=title)
    except FeishuCardError as exc:
        raise DataTaskNotificationError(str(exc), code=exc.code) from exc

    img_nodes = [
        node
        for card_item in cards
        for node in _collect_card_img_placeholders(card_item)
    ]
    if len(img_nodes) != len(T27_EXPECTED_CHARTS):
        raise DataTaskNotificationPrepError(
            f"Rendered T27 Card 2.0 expected {len(T27_EXPECTED_CHARTS)} image placeholders, got {len(img_nodes)}"
        )
    for idx, node in enumerate(img_nodes):
        expected_placeholder = snapshot_entries[idx]["placeholder"]
        if node.get("path") != expected_placeholder:
            raise DataTaskNotificationPrepError(
                "Rendered T27 Card 2.0 placeholder order mismatch"
            )

    if any(_card_contains_raw_img_marker(card_item) for card_item in cards):
        raise DataTaskNotificationPrepError(
            "Unresolved raw IMG: marker remained in rendered T27 card"
        )

    by_placeholder = {entry["placeholder"]: entry for entry in snapshot_entries}
    feishu_cards_out: list[dict[str, Any]] = []
    for card_item in cards:
        card_placeholders = _collect_card_img_placeholders(card_item)
        card_images = [
            by_placeholder[node["path"]]
            for node in card_placeholders
            if isinstance(node.get("path"), str) and node["path"] in by_placeholder
        ]
        feishu_cards_out.append({"card": card_item, "images": card_images})

    outbox: dict[str, Any] = {
        "summary": title,
        "feishu_cards": feishu_cards_out,
    }
    if redactor is not None:
        redacted_val = redactor.redact_value(outbox)
        if isinstance(redacted_val, dict):
            return redacted_val
    return outbox


def _build_asia_leverage_cards(
    entry: DataTaskManifestEntry,
    payload: dict[str, Any] | None,
    stdout_text: str,
    *,
    workspace_dir: Path | None,
    run_artifacts_dir: Path | None,
    redactor: Any | None = None,
    **_: Any,
) -> dict[str, Any] | _SuppressOutbox | None:
    """Build Card 2.0 + 4-market chart snapshots for ``asia-leverage-crossview-daily``."""
    if isinstance(payload, Mapping) and is_feishu_cards_outbox(payload):
        return None
    if workspace_dir is None or run_artifacts_dir is None:
        return None
    md_source = ""
    if isinstance(payload, Mapping):
        md_source = str(payload.get("text") or payload.get("feishu_message") or "")
    if not md_source.strip():
        md_source = str(stdout_text or "").strip()
    return prepare_t27_run_outbox(
        md_source,
        workspace_dir=Path(workspace_dir),
        run_artifacts_dir=Path(run_artifacts_dir),
        redactor=redactor,
    )


# Names a task may give in the manifest's ``message_builder``.
MESSAGE_BUILDERS = {
    "asia_leverage_cards": _build_asia_leverage_cards,
    "fde_weekly": _build_fde_weekly,
    "semi_rescue": _build_semi_rescue,
}

# ``delivery_writeback.kind`` -> (capture before send, apply after a confirmed send).
DELIVERY_WRITEBACKS = {
    "semi_rescue_alert": (_capture_semi_snapshot, _write_semi_rescue_state),
    # The ETF card's Discord copy, made by the workspace's mirror helper (``discord_mirror`` in the manifest).
    "etf_discord_mirror": (_capture_etf_mirror, _etf_mirror_targets),
}
