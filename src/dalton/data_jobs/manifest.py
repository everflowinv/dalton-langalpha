"""Manifest loader and DB seed synchronization for OC-1 deterministic data tasks (§1.1, §2.3.1, §3.1)."""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import importlib.util
import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
import yaml


def _load_task_config_module() -> Any:
    try:
        from src.dalton.data_jobs import task_config

        return task_config
    except ImportError:
        sibling = Path(__file__).resolve().parent / "task_config.py"
        spec = importlib.util.spec_from_file_location("_dalton_data_jobs_task_config", sibling)
        if spec is None or spec.loader is None:
            raise
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


_TASK_CONFIG = _load_task_config_module()
DEFAULT_WORKSPACE_DIR: str = _TASK_CONFIG.DEFAULT_WORKSPACE_DIR
WORKSPACE_PLACEHOLDER: str = _TASK_CONFIG.WORKSPACE_PLACEHOLDER
resolve_default_workspace_dir = _TASK_CONFIG.resolve_default_workspace_dir

# Core ships an empty manifest; a deployment's own manifest replaces it when present.
CORE_MANIFEST_PATH = Path(__file__).resolve().parent / "manifest.yaml"
DEPLOYMENT_MANIFEST_PATH: Path = _TASK_CONFIG.DEPLOYMENT_DATA_JOBS_DIR / "manifest.yaml"


def default_manifest_path() -> Path:
    """Return the deployment manifest when it exists, else Core's empty one."""
    return DEPLOYMENT_MANIFEST_PATH if DEPLOYMENT_MANIFEST_PATH.is_file() else CORE_MANIFEST_PATH


MANIFEST_PATH = default_manifest_path()
DEFAULT_TIMEOUT_SECONDS = 1800
CONTAINER_PYTHON_BIN = "/app/.venv/bin/python"

# Where a run's notification payload comes from (§5.1.3):
# - "outbox_file": the script writes card/items JSON to $DALTON_OUTBOX_FILE (default)
# - "stdout_json": the script prints a JSON object to stdout
# - "stdout_markdown": the script prints a Markdown report to stdout
# - "stdout_text": the script prints a plain-text report to stdout
# - "none": silent data refresh; stdout is never a notification
PayloadSource = Literal["outbox_file", "stdout_json", "stdout_markdown", "stdout_text", "none"]


class MonitorPanelDecl(BaseModel):
    """One monitor panel a task publishes (``src/dalton/monitors/data_job_registry.py``)."""

    slug: str
    title: str
    category: str
    visibility: str = "company"
    rel_dir: str
    entry_file: str = "index.html"
    data_keys: list[str] = Field(default_factory=list)
    sort_order: int | None = None
    shared_rel_dir: str | None = None
    approved_by_admin_user_id: str | None = None
    dependencies_only: bool = False
    status_rel_path: str | None = None
    required_status_sources: list[str] = Field(default_factory=list)


class MessageTargetDecl(BaseModel):
    """Where a built message goes: the channel, and the setting that holds the target id."""

    channel: Literal["discord", "feishu"]
    env: str


class OutboxContractDecl(BaseModel):
    """Payload contract checked when building a task's delivery plan."""

    format: Literal["feishu_cards", "items"]
    item_count: int | None = Field(default=None, ge=1)
    items_need_text_and_media: bool = False


class DataTaskManifestEntry(BaseModel):
    """Single deterministic data task definition loaded from ``manifest.yaml``."""

    task_code: str
    job_key: str
    title: str
    batch_no: int = Field(ge=1, le=4)
    runner: Literal["container", "host"] = "container"
    host_mode: Literal["mirror", "run"] | None = None
    cron: str
    timezone: str
    cutover_cron: str | None = None
    cutover_timezone: str | None = None
    source_lag_retry_crons: list[str] = Field(default_factory=list)
    source_lag_retry_timezone: str | None = None
    timeout_seconds: int | None = None
    no_output_timeout_seconds: int | None = None
    output_max_bytes: int | None = None
    cwd: str = DEFAULT_WORKSPACE_DIR
    command: str
    command_argv: list[str]
    secret_names: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)  # DALTON-HOOK(host-job-secrets): plain task env (e.g. URLs)
    freeze_paths: list[str] = Field(default_factory=list)
    notify_enabled: bool = False
    # One ops-notify alert per task per day when a run ends in failure (after any same-day
    # retries). Set ``false`` for a task that already raises its own failure alert.
    final_failure_alert: bool = True
    payload_source: PayloadSource = "outbox_file"
    # Non-image files a report may attach (images are always allowed).
    text_attachments: list[Literal[".md", ".txt"]] = Field(default_factory=list)
    # A success/failure check registered in ``src/dalton/data_jobs/evaluators.py`` or the
    # deployment's ``evaluators.py`` beside its manifest.
    evaluator: str | None = None
    # Text that, found in the output of a run that exited non-zero without a JSON reason,
    # becomes the run's failure reason and code.
    exit_failure_markers: list[str] = Field(default_factory=list)
    # Host tasks: "bridge" lets the host bridge pick its built-in command instead of
    # sending the manifest argv and cwd.
    host_command: Literal["manifest", "bridge"] = "manifest"
    monitor_panels: list[MonitorPanelDecl] = Field(default_factory=list)
    # Data-root folder whose ``index_meta.json`` / ``status.json`` explain a failed monitor run.
    monitor_failure_state_dir: str | None = None
    # How a run's text becomes the message to send: a name in ``MESSAGE_BUILDERS``
    # (``src/dalton/data_jobs/batch3_messages.py`` plus the deployment's ``builders.py``).
    message_builder: str | None = None
    message_target: MessageTargetDecl | None = None
    # Run-relative path of the Discord copy snapshot the plugin's writeback records
    # (e.g. ``writeback/<name>.json``). When set, that copy also goes to Discord after
    # the main send, to the targets the snapshot lists; the gateway may fetch its files.
    discord_mirror: str | None = None
    # Payload contract checked at delivery-plan build time (reads the deployed manifest;
    # deploys update manifest and code together and restart the process).
    outbox_contract: OutboxContractDecl | None = None
    enabled: bool = False

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        if "cron" not in out and "cron_expr" in out:
            out["cron"] = out["cron_expr"]
        if "cwd" not in out and "workdir" in out:
            out["cwd"] = out["workdir"]
        if out.get("cwd") == WORKSPACE_PLACEHOLDER:
            out["cwd"] = resolve_default_workspace_dir()
        if "job_key" not in out and "name" in out:
            out["job_key"] = out["name"]
        if "secret_names" not in out and "required_secrets" in out:
            out["secret_names"] = out["required_secrets"]
        return out

    @property
    def required_secrets(self) -> list[str]:
        return list(self.secret_names)

    @property
    def cron_expr(self) -> str:
        return self.cron

    @property
    def workdir(self) -> str:
        return self.cwd

    @property
    def name(self) -> str:
        return self.job_key

    @property
    def effective_timeout_seconds(self) -> int:
        return self.timeout_seconds if self.timeout_seconds is not None else DEFAULT_TIMEOUT_SECONDS

    @property
    def effective_source_lag_retry_timezone(self) -> str:
        raw = (self.source_lag_retry_timezone or "").strip()
        return raw or self.timezone

    def resolved_command_argv(self) -> list[str]:
        """Return ``command_argv`` with any ``[REDACTED]`` placeholder restored to ``/app/.venv/bin/python`` (§2.3.1)."""
        return [arg.replace("[REDACTED]", CONTAINER_PYTHON_BIN) for arg in self.command_argv]


class DataTaskManifest(BaseModel):
    """Collection of the 19 OC-1 deterministic data tasks."""

    tasks: list[DataTaskManifestEntry]
    # Settings this deployment's task scripts need, forwarded into task containers
    # alongside Core's own (``task_config.CORE_DATA_TASK_KEY_SPECS``). An entry is a setting
    # name, or a list of the setting followed by its older names. The seed preflight
    # (``scripts/dalton/seed_openclaw_data.sh``) requires each one to be set.
    forwarded_env: list[str | list[str]] = Field(default_factory=list)
    # Settings forwarded the same way that a script falls back from when unset.
    forwarded_env_optional: list[str] = Field(default_factory=list)
    # A setting, then its older names, whose value is a Feishu group the deployment's own
    # helper posts cards to and mirrors; automation completion notifications aimed at that
    # group are skipped (``src/dalton/database/automation_notifications.py``).
    automation_skip_chat_env: list[str] = Field(default_factory=list)

    def by_job_key(self) -> dict[str, DataTaskManifestEntry]:
        return {t.job_key: t for t in self.tasks}

    def by_task_code(self) -> dict[str, DataTaskManifestEntry]:
        return {t.task_code: t for t in self.tasks}


def find_manifest_entry(job_key_or_code: str) -> DataTaskManifestEntry | None:
    """Return the manifest entry for a ``job_key`` or task code such as ``T5``."""
    key = str(job_key_or_code or "").strip()
    if not key:
        return None
    manifest = load_data_task_manifest()
    return manifest.by_job_key().get(key) or manifest.by_task_code().get(key.upper())


def final_failure_alert_enabled(job_key: str) -> bool:
    """Return True when ``job_key`` is a manifest task whose ``final_failure_alert`` is on."""
    entry = load_data_task_manifest().by_job_key().get(str(job_key or "").strip())
    return bool(entry is not None and entry.final_failure_alert)


def discord_mirror_enabled(job_key: str) -> bool:
    """Return True when ``job_key`` is a manifest task that declares ``discord_mirror``."""
    entry = load_data_task_manifest().by_job_key().get(str(job_key or "").strip())
    return bool(entry is not None and entry.discord_mirror)


def discord_mirror_snapshot(job_key: str) -> str | None:
    """Return the run-relative Discord copy snapshot ``job_key`` declares, or ``None``."""
    entry = load_data_task_manifest().by_job_key().get(str(job_key or "").strip())
    return (entry.discord_mirror or None) if entry is not None else None


def manifest_required_env_specs() -> tuple[tuple[str, ...], ...]:
    """Return each required setting as ``(name, *older_names)``.

    ``forwarded_env`` entries first, then every task's ``message_target.env``, without repeats.
    """
    manifest = load_data_task_manifest()
    specs: list[tuple[str, ...]] = []
    for item in manifest.forwarded_env:
        specs.append((item,) if isinstance(item, str) else tuple(item))
    specs.extend((t.message_target.env,) for t in manifest.tasks if t.message_target is not None)
    seen: set[str] = set()
    unique: list[tuple[str, ...]] = []
    for spec in specs:
        if spec and spec[0] not in seen:
            seen.add(spec[0])
            unique.append(spec)
    return tuple(unique)


def manifest_forwarded_env_keys() -> tuple[str, ...]:
    """Return every setting name the manifest forwards into task containers, in manifest order."""
    keys = [key for spec in manifest_required_env_specs() for key in spec]
    keys.extend(load_data_task_manifest().forwarded_env_optional)
    return tuple(dict.fromkeys(keys))


def automation_skip_chat_id() -> str:
    """Return the bare Feishu chat id named by ``automation_skip_chat_env``, or ``""``.

    The first setting with a value wins; ``feishu:chat:<id>`` and a bare ``oc_`` id both work.
    """
    for key in load_data_task_manifest().automation_skip_chat_env:
        raw = os.getenv(key, "").strip()
        if raw.lower().startswith("feishu:chat:"):
            raw = raw.split(":", 2)[-1].strip()
        if raw:
            return raw
    return ""


@lru_cache(maxsize=4)
def load_data_task_manifest(path: Path | str | None = None) -> DataTaskManifest:
    """Load and validate the data-task manifest (``default_manifest_path()`` unless ``path`` is given)."""
    target = Path(path) if path is not None else default_manifest_path()
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return DataTaskManifest.model_validate(raw)


def load_manifest_entries(path: Path | str | None = None) -> list[DataTaskManifestEntry]:
    """Return the ordered list of manifest entries."""
    return list(load_data_task_manifest(path).tasks)


async def sync_manifest_to_db(conn: Any, manifest: DataTaskManifest | None = None) -> int:
    """Idempotently synchronize the 19 task definitions into ``dalton_data_task_defs`` (§3.1, §7.1.5).

    Newly inserted rows initialize ``cron_expr``, ``timezone``, ``enabled``, ``notify_enabled``,
    and ``audit_history`` (``version = 1`` baseline snapshot) from ``manifest.yaml`` (excluding
    ``cutover_cron`` / ``cutover_timezone``). Existing rows keep their versioned/runtime state
    (``cron_expr``, ``timezone``, ``enabled``, ``notify_enabled``, ``paused_by_user``,
    ``consecutive_failures``, ``config_version``, ``active_version``, ``updated_by``, ``audit_history``)
    while static execution fields (``task_code``, ``title``, ``batch_no``, ``runner``,
    ``timeout_seconds``, ``no_output_timeout_seconds``, ``command_argv``, ``workdir``,
    ``required_secrets``) are updated from ``manifest.yaml``.
    """
    loaded = manifest or load_data_task_manifest()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    count = 0
    async with conn.cursor() as cur:
        for entry in loaded.tasks:
            initial_audit = [
                {
                    "version": 1,
                    "prev_version": None,
                    "actor_user_id": "system",
                    "changed_at": now_iso,
                    "action": "seed",
                    "changes": {},
                    "snapshot": {
                        "enabled": bool(entry.enabled),
                        "notify_routes": [],
                        "cron_expr": entry.cron_expr,
                        "timezone": entry.timezone,
                    },
                }
            ]
            await cur.execute(
                """
                INSERT INTO dalton_data_task_defs (
                    job_key,
                    task_code,
                    title,
                    batch_no,
                    runner,
                    cron_expr,
                    timezone,
                    timeout_seconds,
                    no_output_timeout_seconds,
                    command_argv,
                    workdir,
                    required_secrets,
                    notify_enabled,
                    enabled,
                    paused_by_user,
                    consecutive_failures,
                    config_version,
                    active_version,
                    updated_by,
                    audit_history,
                    updated_at
                ) VALUES (
                    %(job_key)s,
                    %(task_code)s,
                    %(title)s,
                    %(batch_no)s,
                    %(runner)s,
                    %(cron_expr)s,
                    %(timezone)s,
                    %(timeout_seconds)s,
                    %(no_output_timeout_seconds)s,
                    %(command_argv)s::jsonb,
                    %(workdir)s,
                    %(required_secrets)s::jsonb,
                    %(notify_enabled)s,
                    %(enabled)s,
                    FALSE,
                    0,
                    1,
                    1,
                    NULL,
                    %(audit_history)s::jsonb,
                    NOW()
                )
                ON CONFLICT (job_key) DO UPDATE SET
                    task_code                 = EXCLUDED.task_code,
                    title                     = EXCLUDED.title,
                    batch_no                  = EXCLUDED.batch_no,
                    runner                    = EXCLUDED.runner,
                    timeout_seconds           = EXCLUDED.timeout_seconds,
                    no_output_timeout_seconds = EXCLUDED.no_output_timeout_seconds,
                    command_argv              = EXCLUDED.command_argv,
                    workdir                   = EXCLUDED.workdir,
                    required_secrets          = EXCLUDED.required_secrets,
                    updated_at                = NOW()
                """,
                {
                    "job_key": entry.job_key,
                    "task_code": entry.task_code,
                    "title": entry.title,
                    "batch_no": entry.batch_no,
                    "runner": entry.runner,
                    "cron_expr": entry.cron_expr,
                    "timezone": entry.timezone,
                    "timeout_seconds": entry.timeout_seconds,
                    "no_output_timeout_seconds": entry.no_output_timeout_seconds,
                    "command_argv": json.dumps(entry.resolved_command_argv(), ensure_ascii=False),
                    "workdir": entry.workdir,
                    "required_secrets": json.dumps(entry.secret_names, ensure_ascii=False),
                    "notify_enabled": entry.notify_enabled,
                    "enabled": entry.enabled,
                    "audit_history": json.dumps(initial_audit, ensure_ascii=False),
                },
            )
            count += 1
    return count
