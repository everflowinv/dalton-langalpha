"""OC-1 batch-3 message construction and post-confirm writeback.

Core keeps the shared builders (``plain_text``, ``announce_stdout``) and the ETF-style
Discord mirror writeback. A deployment adds its own builders and writeback kinds in
``builders.py`` beside its task manifest (``plugins/dalton_data/data_jobs/``), loaded
by file path at import when the file exists.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping

from src.dalton.data_jobs.manifest import DataTaskManifestEntry, find_manifest_entry
from src.dalton.data_jobs.notification_payloads import DataTaskNotificationPrepError
from src.dalton.data_jobs.task_config import (
    DEPLOYMENT_DATA_JOBS_DIR,
    get_everflow_data_task_default,
    parse_data_tasks_env_file,
)

logger = logging.getLogger(__name__)

# A task names its message builder and target in the task manifest
# (``message_builder`` / ``message_target``); the target field holds the name of the
# setting whose value is the chat or user id. That value resolves in priority order:
#   1) the environment variable
#   2) $DALTON_DATA_TASKS_CONFIG or <workspace>/config/data_tasks.env
#   3) the deployment's everflow_defaults.yaml (plugins/dalton_data/data_jobs/, read when present)


def _read_data_task_config_file(config_path: Path) -> dict[str, str]:
    return parse_data_tasks_env_file(config_path)


def _resolve_target_from_config(
    env_key: str,
    *,
    fallback_value: str = "",
    workspace_dir: Path | None = None,
) -> str:
    env_val = (os.environ.get(env_key) or "").strip()
    if env_val:
        return env_val
    cfg_override = (os.environ.get("DALTON_DATA_TASKS_CONFIG") or "").strip()
    if cfg_override:
        cfg_path = Path(cfg_override)
        if not cfg_path.is_absolute() and workspace_dir is not None:
            cfg_path = Path(workspace_dir) / cfg_path
        val = _read_data_task_config_file(cfg_path).get(env_key, "").strip()
        if val:
            return val
    else:
        cfg_candidates: list[Path] = []
        if workspace_dir is not None:
            cfg_candidates.append(Path(workspace_dir) / "config" / "data_tasks.env")
        for var in ("DALTON_DATA_TASK_WORKSPACE", "DALTON_WORKSPACE", "OPENCLAW_WORKSPACE", "WORKDIR"):
            raw_ws = (os.environ.get(var) or "").strip()
            if raw_ws:
                cfg_candidates.append(Path(raw_ws) / "config" / "data_tasks.env")
        for cfg_path in cfg_candidates:
            val = _read_data_task_config_file(cfg_path).get(env_key, "").strip()
            if val:
                return val
    everflow_default = get_everflow_data_task_default(env_key)
    if everflow_default:
        return everflow_default
    return fallback_value.strip()


def _require_target(
    env_key: str,
    *,
    fallback_value: str = "",
    workspace_dir: Path | None = None,
) -> str:
    target = _resolve_target_from_config(
        env_key,
        fallback_value=fallback_value,
        workspace_dir=workspace_dir,
    )
    if not target:
        raise DataTaskNotificationPrepError(
            f"未配置 {env_key}（请设置环境变量或在 config/data_tasks.env 中配置）"
        )
    return target


class _SuppressOutbox:
    """Sentinel: this run has nothing to notify."""


SUPPRESS_OUTBOX = _SuppressOutbox()


def _workspace_root(workspace: Path) -> Path:
    root = Path(workspace)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"workspace 不可用：{root}")
    resolved = root.resolve(strict=True)
    if resolved != root and root.is_symlink():
        raise ValueError(f"workspace 不能是软链接：{root}")
    return resolved


def _contained(workspace: Path, raw: str, *, must_exist: bool = False) -> Path:
    """Resolve ``raw`` inside ``workspace``. Reject ``..``, absolute escapes, and symlinks."""
    root = _workspace_root(workspace)
    text = str(raw or "").strip()
    if not text or "\x00" in text:
        raise ValueError("路径为空或含空字符")
    raw_path = Path(text)
    if ".." in raw_path.parts:
        raise ValueError(f"路径越界：{text}")
    if raw_path.is_absolute():
        try:
            rel_path = Path(os.path.abspath(raw_path)).relative_to(root)
        except ValueError as exc:
            raise ValueError(f"路径越出 workspace：{text}") from exc
    else:
        rel_path = raw_path
    parts = [part for part in rel_path.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"路径越界：{text}")
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"拒绝软链接：{current}")
    resolved = current.resolve(strict=False)
    if not resolved.is_relative_to(root) or resolved == root:
        raise ValueError(f"路径越出 workspace：{text}")
    if must_exist and not current.is_file():
        raise ValueError(f"文件不存在：{current}")
    return current


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    if target.is_symlink():
        raise ValueError(f"拒绝写入软链接：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".tmp.{target.name}.{os.getpid()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _read_json_file(path: Path) -> Any:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"JSON 文件不可读：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def canonical_route_target(channel: str, openclaw_target: str) -> str:
    """Map an OpenClaw ``channel`` + ``target`` to a Dalton notify route string.

    Discord ``user:`` / ``channel:`` and Feishu ``user:`` / ``chat:`` keep their
    prefix. A bare Feishu chat id ``oc_…`` becomes ``feishu:chat:oc_…``.
    """
    platform = str(channel or "").strip().lower()
    target = str(openclaw_target or "").strip()
    if platform == "discord" and (target.startswith("user:") or target.startswith("channel:")):
        return f"discord:{target}"
    if platform == "feishu" and (target.startswith("user:") or target.startswith("chat:")):
        return f"feishu:{target}"
    if platform == "feishu" and target.startswith("oc_"):
        return f"feishu:chat:{target}"
    raise ValueError(f"无法转换成通知路由目标：{platform} {target}")


def adjust_batch3_payload(
    *,
    job_key: str,
    payload: dict[str, Any] | None,
    stdout_text: str = "",
    workspace_dir: Path | None = None,
    config_workspace_dir: Path | None = None,
    run_artifacts_dir: Path | None = None,
) -> dict[str, Any] | _SuppressOutbox | None:
    """Return a replacement outbox, ``SUPPRESS_OUTBOX``, or None to keep ``payload``.

    The task's ``message_builder`` in the manifest picks the builder; a task without
    one keeps its payload.
    """
    entry = find_manifest_entry(job_key)
    if entry is None or entry.message_builder is None:
        return None
    builder = MESSAGE_BUILDERS.get(entry.message_builder)
    if builder is None:
        raise DataTaskNotificationPrepError(
            f"任务 {entry.job_key} 的 message_builder {entry.message_builder} 未登记"
        )
    return builder(
        entry,
        payload,
        stdout_text,
        workspace_dir=workspace_dir,
        config_workspace_dir=config_workspace_dir if config_workspace_dir is not None else workspace_dir,
        run_artifacts_dir=run_artifacts_dir,
    )


def _target_spec(entry: DataTaskManifestEntry) -> tuple[str, str]:
    target = entry.message_target
    if target is None:
        raise DataTaskNotificationPrepError(f"任务 {entry.job_key} 未在任务清单里声明 message_target")
    return target.channel, target.env


def _build_plain_text(
    entry: DataTaskManifestEntry,
    payload: dict[str, Any] | None,
    stdout_text: str,
    *,
    config_workspace_dir: Path | None,
    **_: Any,
) -> dict[str, Any] | _SuppressOutbox | None:
    channel, env_key = _target_spec(entry)
    return _adjust_plain_discord(
        payload,
        stdout_text,
        job_key=entry.job_key,
        target_env_key=env_key,
        workspace_dir=config_workspace_dir,
        suppress_no_reply=True,
        channel=channel,
    )


def _build_announce_stdout(
    entry: DataTaskManifestEntry,
    payload: dict[str, Any] | None,
    stdout_text: str,
    *,
    config_workspace_dir: Path | None,
    **_: Any,
) -> dict[str, Any] | _SuppressOutbox | None:
    channel, env_key = _target_spec(entry)
    return _adjust_announce_stdout(
        payload,
        stdout_text,
        job_key=entry.job_key,
        channel=channel,
        target_env_key=env_key,
        workspace_dir=config_workspace_dir,
    )


def _adjust_plain_discord(
    payload: dict[str, Any] | None,
    stdout_text: str,
    *,
    job_key: str,
    target: str = "",
    target_env_key: str = "",
    fallback_target: str = "",
    workspace_dir: Path | None = None,
    suppress_no_reply: bool,
    channel: str = "discord",
) -> dict[str, Any] | _SuppressOutbox | None:
    text = stdout_text if stdout_text else str((payload or {}).get("text") or "")
    if not text.strip():
        return SUPPRESS_OUTBOX
    first = text.splitlines()[0].strip() if text.splitlines() else ""
    if suppress_no_reply and first == "NO_REPLY":
        return SUPPRESS_OUTBOX
    resolved_target = target.strip()
    if not resolved_target and target_env_key:
        resolved_target = _require_target(
            target_env_key,
            fallback_value=fallback_target,
            workspace_dir=workspace_dir,
        )
    out = dict(payload or {})
    out["job_key"] = job_key
    out["format"] = "text"
    out["channel"] = channel
    out["target"] = resolved_target
    out["text"] = text
    out["feishu_message"] = text
    out["preserve_exact_text"] = True
    out.pop("notify_on_failure", None)
    return out


def _adjust_announce_stdout(
    payload: dict[str, Any] | None,
    stdout_text: str,
    *,
    job_key: str,
    channel: str,
    target: str = "",
    target_env_key: str = "",
    fallback_target: str = "",
    workspace_dir: Path | None = None,
) -> dict[str, Any] | _SuppressOutbox | None:
    """Send the same stdout OpenClaw announce would, including a failure sentence.

    Empty text and a first line of ``NO_REPLY`` are dropped. A kept message is
    marked ``notify_on_failure`` so a non-zero exit that still printed the
    sentence (a-share's eight-failure line) is not skipped.
    """
    adjusted = _adjust_plain_discord(
        payload,
        stdout_text,
        job_key=job_key,
        target=target,
        target_env_key=target_env_key,
        fallback_target=fallback_target,
        workspace_dir=workspace_dir,
        suppress_no_reply=True,
        channel=channel,
    )
    if adjusted is SUPPRESS_OUTBOX or not isinstance(adjusted, dict):
        return adjusted
    adjusted["route_target"] = canonical_route_target(channel, str(adjusted["target"]))
    adjusted["notify_on_failure"] = True
    return adjusted


def _writeback_snapshot_dir(run_artifacts_dir: Path | None) -> Path:
    if run_artifacts_dir is None:
        raise ValueError("写回缺少该次运行的快照目录")
    snap = Path(run_artifacts_dir) / "writeback"
    if snap.is_symlink() or not snap.is_dir():
        raise ValueError("写回快照目录不存在")
    return snap


def _snapshot_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def capture_delivery_writeback_snapshot(
    outbox: Mapping[str, Any],
    *,
    workspace: Path | str,
    run_dir: Path | str,
) -> dict[str, Any]:
    """Copy this run's writeback inputs under ``run_dir/writeback`` and mark pending.

    A later confirm reads only these files. ``delivery_writeback.kind`` picks the
    capture in ``DELIVERY_WRITEBACKS``; a missing required source raises. A missing
    ETF mirror helper does not: the Feishu card still goes out and the mirror is
    recorded as skipped.
    """
    if not isinstance(outbox, Mapping):
        raise ValueError("写回 outbox 不是对象")
    payload = dict(outbox)
    raw_spec = payload.get("delivery_writeback")
    if not isinstance(raw_spec, Mapping):
        raise ValueError("写回缺少 delivery_writeback")
    spec = dict(raw_spec)
    kind = str(spec.get("kind") or "")
    root = _workspace_root(Path(workspace))
    snap_dir = Path(run_dir) / "writeback"
    if snap_dir.exists() and (snap_dir.is_symlink() or not snap_dir.is_dir()):
        raise ValueError("写回快照目录非法")
    snap_dir.mkdir(parents=True, exist_ok=True)
    handlers = DELIVERY_WRITEBACKS.get(kind)
    if handlers is None:
        raise ValueError(f"未知写回类型：{kind}")
    handlers[0](payload, spec, root, snap_dir)
    payload["delivery_writeback"] = spec
    payload["writeback_status"] = "pending"
    return payload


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


def apply_confirmed_delivery_writeback(
    outbox: Mapping[str, Any] | None,
    workspace: Path | str,
    delivery_status: str,
    *,
    run_artifacts_dir: Path | None = None,
) -> list[str]:
    """Apply this run's snapshotted writeback. Return ETF Discord targets still to send.

    No-op unless delivery is confirmed. A second call for the same run does not
    append another history line, refresh ``news_seen`` timestamps, or flip
    ``sent`` again. Callers must not invoke this when delivery failed.
    """
    if delivery_status != "dispatched":
        return []
    if not isinstance(outbox, Mapping):
        return []
    spec = outbox.get("delivery_writeback")
    if not isinstance(spec, Mapping):
        return []
    kind = str(spec.get("kind") or "")
    root = _workspace_root(Path(workspace))
    handlers = DELIVERY_WRITEBACKS.get(kind)
    if handlers is None:
        # e.g. the deployment's builders.py failed to load: fail so the retry scan picks it up.
        raise ValueError(f"未知写回类型：{kind}")
    return list(handlers[1](root, spec, run_artifacts_dir) or [])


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


# Builders a task may name in the manifest's ``message_builder``.
MESSAGE_BUILDERS: dict[str, Callable[..., dict[str, Any] | _SuppressOutbox | None]] = {
    "plain_text": _build_plain_text,
    "announce_stdout": _build_announce_stdout,
}

# ``delivery_writeback.kind`` -> (capture before send, apply after a confirmed send).
# Capture is ``(outbox, spec, workspace, snapshot_dir)``; apply is
# ``(workspace, spec, run_artifacts_dir)`` and returns Discord mirror targets still to send.
DELIVERY_WRITEBACKS: dict[str, tuple[Callable[..., None], Callable[..., list[str] | None]]] = {
    "etf_discord_mirror": (_capture_etf_mirror, _etf_mirror_targets),
}

DEPLOYMENT_BUILDERS_PATH = DEPLOYMENT_DATA_JOBS_DIR / "builders.py"


def load_deployment_builders(path: Path = DEPLOYMENT_BUILDERS_PATH) -> ModuleType | None:
    """Merge a deployment's ``MESSAGE_BUILDERS`` / ``DELIVERY_WRITEBACKS`` from ``path``.

    Core has no such file and gets None. A file that fails to load is logged and
    skipped, so Core's own builders stay usable.
    """
    if not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("dalton_deployment_data_job_builders", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        builders = dict(getattr(module, "MESSAGE_BUILDERS", {}))
        writebacks = dict(getattr(module, "DELIVERY_WRITEBACKS", {}))
    except Exception:
        logger.exception("Deployment data-task builders failed to load from %s", path)
        return None
    MESSAGE_BUILDERS.update(builders)
    DELIVERY_WRITEBACKS.update(writebacks)
    return module


DEPLOYMENT_BUILDERS = load_deployment_builders()
