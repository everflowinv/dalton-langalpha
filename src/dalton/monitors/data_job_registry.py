"""Registered data-job -> host directory -> monitor bindings and contained FileSource."""

from __future__ import annotations

import json
import logging
import os
import stat as stat_mod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from html import escape as html_escape
from pathlib import Path
from typing import cast

from src.dalton.data_jobs.manifest import load_manifest_entries
from src.dalton.monitors.models import (
    MONITOR_CATEGORIES,
    MONITOR_VISIBILITIES,
    MonitorCategory,
    MonitorVisibility,
)
from src.server.services.served_paths import may_be_artifact

logger = logging.getLogger(__name__)

MAX_HOST_FILE_BYTES = 25 * 1024 * 1024
_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)

# Built-in bilingual demo UI copy kept in Python so backend container images
# (which do not bundle web/src/locales) never degrade to fallback text.
_DEMO_COPY: dict[str, dict[str, str]] = {
    "zh-CN": {
        "title": "实时数据监控示例",
        "waiting": "等待数据刷新…",
        "unavailable": "数据暂不可用",
        "dataAsOfPrefix": "数据时间：",
        "requestFailed": "请求失败",
    },
    "en-US": {
        "title": "Realtime Monitor Demo",
        "waiting": "Waiting for data refresh…",
        "unavailable": "Data unavailable",
        "dataAsOfPrefix": "Data as of: ",
        "requestFailed": "Request failed",
    },
}


def _load_demo_copy(locale: str = "zh-CN") -> dict[str, str]:
    clean = "en-US" if locale.lower().startswith("en") else "zh-CN"
    return dict(_DEMO_COPY[clean])


@dataclass(frozen=True)
class MonitorDataJobBinding:
    """Pre-registered mapping from a deterministic data job to a host output folder."""

    job_key: str
    slug: str
    title: str
    category: MonitorCategory
    visibility: MonitorVisibility
    rel_dir: str
    entry_file: str = "index.html"
    data_keys: tuple[str, ...] = ()
    sort_order: int | None = None
    shared_rel_dir: str | None = None
    # Required when visibility == "public": the approving administrator whose current
    # admin tier is re-verified on every public data-job republish.
    approved_by_admin_user_id: str | None = None
    # When True, snapshot only the entry file and static references found by
    # walk_manifest (plus same-directory / data/*.json files, skipping unrelated siblings).
    dependencies_only: bool = False
    # Optional per-panel source health validation against a status.json under data_root
    # (or custom callable returning ``(ok, error_reason)``).
    status_rel_path: str | None = None
    required_status_sources: tuple[str, ...] = ()
    source_health_check: Callable[[Path], tuple[bool, str | None]] | None = None


def _bindings_from_manifest() -> dict[str, tuple[MonitorDataJobBinding, ...]]:
    """Panels each data task declares under ``monitor_panels`` in the task manifest."""
    out: dict[str, tuple[MonitorDataJobBinding, ...]] = {}
    for entry in load_manifest_entries():
        if not entry.monitor_panels:
            continue
        out[entry.job_key] = tuple(
            MonitorDataJobBinding(
                job_key=entry.job_key,
                slug=panel.slug,
                title=panel.title,
                category=cast(MonitorCategory, panel.category),
                visibility=cast(MonitorVisibility, panel.visibility),
                rel_dir=panel.rel_dir,
                entry_file=panel.entry_file,
                data_keys=tuple(panel.data_keys),
                sort_order=panel.sort_order,
                shared_rel_dir=panel.shared_rel_dir,
                approved_by_admin_user_id=panel.approved_by_admin_user_id,
                dependencies_only=panel.dependencies_only,
                status_rel_path=panel.status_rel_path,
                required_status_sources=tuple(panel.required_status_sources),
            )
            for panel in entry.monitor_panels
        )
    return out


# Only pre-registered job_keys and their fixed relative output folders under
# ``data_root`` may be published by data tasks. Arbitrary caller paths are rejected.
# Core registers its demo; each task's own panels come from the task manifest
# (added by ``_register_manifest_panels`` below).
MONITOR_DATA_JOB_REGISTRY: dict[
    str, MonitorDataJobBinding | tuple[MonitorDataJobBinding, ...]
] = {
    "monitor-live-demo": MonitorDataJobBinding(
        job_key="monitor-live-demo",
        slug="live-demo",
        title=_DEMO_COPY["zh-CN"]["title"],
        category="overview",
        visibility="company",
        rel_dir="research-outputs/monitor-demo",
        entry_file="index.html",
        data_keys=("metrics",),
    ),
}


def get_registered_monitor_bindings(job_key: str) -> tuple[MonitorDataJobBinding, ...]:
    entry = MONITOR_DATA_JOB_REGISTRY.get(str(job_key or "").strip())
    if entry is None:
        return ()
    if isinstance(entry, MonitorDataJobBinding):
        return (entry,)
    return tuple(entry)


def get_registered_monitor_job(job_key: str) -> MonitorDataJobBinding | None:
    bindings = get_registered_monitor_bindings(job_key)
    return bindings[0] if bindings else None


def get_registered_monitor_binding_by_slug(
    job_key: str, slug: str
) -> MonitorDataJobBinding | None:
    clean_slug = str(slug or "").strip()
    for binding in get_registered_monitor_bindings(job_key):
        if binding.slug == clean_slug:
            return binding
    return None


def inspect_binding_source_health(
    data_root: Path,
    binding: MonitorDataJobBinding,
) -> dict[str, object]:
    """Evaluate per-panel source health declared on ``binding`` under ``data_root`` and return
    structured health metadata (including ``source_lag_only``, ``failure_categories``, and
    ``target_trade_date`` read strictly from ``status.json``)."""
    if binding.source_health_check is not None:
        ok, err = binding.source_health_check(data_root)
        return {
            "ok": bool(ok),
            "error": err,
            "source_lag_only": False,
            "failure_categories": [],
            "target_trade_date": None,
        }
    if not binding.status_rel_path or not binding.required_status_sources:
        return {
            "ok": True,
            "error": None,
            "source_lag_only": False,
            "failure_categories": [],
            "target_trade_date": None,
        }
    parts = _split_clean_rel_parts(binding.status_rel_path, allow_leading_slash=False)
    if not parts:
        return {
            "ok": False,
            "error": f"非法状态文件路径: {binding.status_rel_path}",
            "source_lag_only": False,
            "failure_categories": ["invalid_status_path"],
            "target_trade_date": None,
        }
    status_path = data_root.joinpath(*parts)
    if status_path.is_symlink():
        return {
            "ok": False,
            "error": f"状态文件不允许符号链接: {binding.status_rel_path}",
            "source_lag_only": False,
            "failure_categories": ["status_symlink"],
            "target_trade_date": None,
        }
    if not status_path.is_file():
        return {
            "ok": False,
            "error": f"缺少面板数据源状态文件: {binding.status_rel_path}",
            "source_lag_only": False,
            "failure_categories": ["missing_status_file"],
            "target_trade_date": None,
        }
    try:
        doc = json.loads(status_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return {
            "ok": False,
            "error": f"读取面板数据源状态失败: {exc}",
            "source_lag_only": False,
            "failure_categories": ["status_read_error"],
            "target_trade_date": None,
        }
    if not isinstance(doc, dict):
        return {
            "ok": False,
            "error": "面板数据源状态格式无效",
            "source_lag_only": False,
            "failure_categories": ["invalid_status_format"],
            "target_trade_date": None,
        }
    sources = doc.get("sources")
    if not isinstance(sources, dict):
        return {
            "ok": False,
            "error": "面板数据源状态缺少 sources 字段",
            "source_lag_only": False,
            "failure_categories": ["missing_sources_field"],
            "target_trade_date": None,
        }
    failures: list[str] = []
    failing_lag_flags: list[bool] = []
    failure_categories: list[str] = []
    target_dates: list[str] = []
    for key in binding.required_status_sources:
        ent = sources.get(key)
        if not isinstance(ent, dict):
            failures.append(f"{key}：缺少源状态")
            failing_lag_flags.append(False)
            failure_categories.append(f"missing_source:{key}")
            continue
        if not ent.get("ok") or ent.get("stale"):
            label = str(ent.get("label") or key)
            reason = str(ent.get("reason") or "来源采集失败").strip()
            last_ok = str(ent.get("last_success_at") or "无").strip()
            failures.append(f"{label}未更新（上次成功：{last_ok}，原因：{reason}）")
            failing_lag_flags.append(ent.get("source_lag_only") is True)
            raw_cats = ent.get("failure_categories")
            if isinstance(raw_cats, list):
                for c in raw_cats:
                    cs = str(c).strip()
                    if cs and cs not in failure_categories:
                        failure_categories.append(cs)
            td = str(ent.get("target_trade_date") or "").strip()
            if td and td not in target_dates:
                target_dates.append(td)
    if failures:
        return {
            "ok": False,
            "error": "；".join(failures),
            "source_lag_only": bool(failing_lag_flags) and all(failing_lag_flags),
            "failure_categories": failure_categories,
            "target_trade_date": target_dates[0] if target_dates else None,
        }
    return {
        "ok": True,
        "error": None,
        "source_lag_only": False,
        "failure_categories": [],
        "target_trade_date": None,
    }


def check_binding_source_health(
    data_root: Path,
    binding: MonitorDataJobBinding,
) -> tuple[bool, str | None]:
    """Evaluate per-panel source health declared on ``binding`` under ``data_root``."""
    info = inspect_binding_source_health(data_root, binding)
    return bool(info["ok"]), info["error"] if isinstance(info["error"], str) else None


def validate_monitor_data_job_registry(
    registry: dict[str, MonitorDataJobBinding | tuple[MonitorDataJobBinding, ...]] | None = None,
) -> None:
    """Ensure every registered data-job binding has a globally unique slug and entry path."""
    seen_slugs: dict[str, str] = {}
    seen_entry_paths: dict[str, str] = {}
    target = MONITOR_DATA_JOB_REGISTRY if registry is None else registry
    for reg_key, entry in target.items():
        bindings = (entry,) if isinstance(entry, MonitorDataJobBinding) else tuple(entry)
        if not bindings:
            raise ValueError(f"Empty binding list for data job {reg_key!r}")
        for binding in bindings:
            if binding.job_key != reg_key:
                raise ValueError(
                    f"Binding job_key mismatch: registry={reg_key!r}, binding={binding.job_key!r}"
                )
            if binding.category not in MONITOR_CATEGORIES:
                raise ValueError(f"Unknown monitor category {binding.category!r} in {reg_key!r}")
            if binding.visibility not in MONITOR_VISIBILITIES:
                raise ValueError(f"Unknown monitor visibility {binding.visibility!r} in {reg_key!r}")
            if binding.slug in seen_slugs:
                raise ValueError(
                    f"Duplicate monitor slug {binding.slug!r} in {reg_key!r} and {seen_slugs[binding.slug]!r}"
                )
            seen_slugs[binding.slug] = reg_key
            entry_path = f"{binding.slug}/{binding.entry_file}"
            if entry_path in seen_entry_paths:
                raise ValueError(
                    f"Duplicate monitor entry path {entry_path!r} in {reg_key!r} and {seen_entry_paths[entry_path]!r}"
                )
            seen_entry_paths[entry_path] = reg_key



def _register_manifest_panels() -> None:
    """Add the manifest's panels; a bad manifest leaves Core's panels only, so the backend still starts."""
    try:
        candidate = {**MONITOR_DATA_JOB_REGISTRY, **_bindings_from_manifest()}
        validate_monitor_data_job_registry(candidate)
    except Exception:
        logger.exception("Data-task manifest monitor panels unusable; registering Core panels only")
        return
    MONITOR_DATA_JOB_REGISTRY.update(candidate)


validate_monitor_data_job_registry()
_register_manifest_panels()


def _split_clean_rel_parts(raw_rel: str, *, allow_leading_slash: bool = False) -> list[str] | None:
    text = str(raw_rel or "").strip()
    if allow_leading_slash:
        text = text.lstrip("/")
    elif text.startswith("/"):
        return None
    if not text or "\\" in text or "\x00" in text:
        return None
    parts = text.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        return None
    return parts


def _open_dir_chain_fd(base_dir: Path, rel_segments: list[str]) -> int:
    """Open ``base_dir`` once and descend ``rel_segments`` using ``dir_fd`` + ``O_NOFOLLOW``.

    Returns an open directory descriptor pinned to the leaf directory inode so later
    enumeration/stat/read operations never re-traverse parent paths.
    """
    if base_dir.is_symlink():
        raise ValueError(f"Symlink not allowed at base directory: {base_dir}")
    cur = base_dir
    for seg in rel_segments:
        cur = cur / seg
        if cur.is_symlink():
            raise ValueError(f"Symlink not allowed in registered path: {seg}")

    fd = os.open(base_dir, _DIR_OPEN_FLAGS)
    try:
        for seg in rel_segments:
            next_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _descend_dir_fd(base_fd: int, rel_segments: list[str]) -> int:
    """Duplicate ``base_fd`` and descend ``rel_segments`` using ``dir_fd`` + ``O_NOFOLLOW``."""
    fd = os.dup(base_fd)
    try:
        for seg in rel_segments:
            next_fd = os.open(seg, _DIR_OPEN_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def resolve_registered_job_dir(data_root: Path, binding: MonitorDataJobBinding) -> Path:
    """Validate each segment of ``binding.rel_dir`` inside ``data_root`` without following symlinks."""
    parts = _split_clean_rel_parts(binding.rel_dir, allow_leading_slash=False)
    if not parts:
        raise ValueError(f"Invalid registered monitor relative dir: {binding.rel_dir}")
    try:
        fd = _open_dir_chain_fd(data_root, parts)
        os.close(fd)
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError(
            f"Registered monitor dir unavailable or contains symlink ({exc}): {binding.rel_dir}"
        ) from exc
    return data_root.joinpath(*parts)


class HostDirFileSource:
    """Containment-enforced ``FileSource`` holding an open ``dir_fd`` with ``O_NOFOLLOW`` traversal."""

    def __init__(self, root_dir: Path, *, _root_fd: int | None = None) -> None:
        if _root_fd is not None:
            self._root = root_dir
            self._root_fd: int | None = _root_fd
        else:
            if root_dir.is_symlink():
                raise ValueError("Monitor source root directory must not be a symlink")
            self._root = root_dir
            self._root_fd = os.open(root_dir, _DIR_OPEN_FLAGS)

    @classmethod
    def open_registered_dir(
        cls, data_root: Path, rel_dir: str
    ) -> HostDirFileSource:
        """Validate ``rel_dir`` from trusted ``data_root`` and keep the opened leaf ``dir_fd``."""
        parts = _split_clean_rel_parts(rel_dir, allow_leading_slash=False)
        if not parts:
            raise ValueError(f"Invalid registered monitor relative dir: {rel_dir}")
        try:
            fd = _open_dir_chain_fd(data_root, parts)
        except ValueError:
            raise
        except OSError as exc:
            raise ValueError(
                f"Registered monitor dir unavailable or contains symlink ({exc}): {rel_dir}"
            ) from exc
        return cls(data_root.joinpath(*parts), _root_fd=fd)

    @classmethod
    def open_registered(
        cls, data_root: Path, binding: MonitorDataJobBinding
    ) -> HostDirFileSource:
        """Validate ``binding.rel_dir`` from trusted ``data_root`` and keep the opened leaf ``dir_fd``."""
        return cls.open_registered_dir(data_root, binding.rel_dir)

    def close(self) -> None:
        if self._root_fd is not None:
            try:
                os.close(self._root_fd)
            except OSError:
                pass
            self._root_fd = None

    def __enter__(self) -> HostDirFileSource:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    def _require_root_fd(self) -> int:
        if self._root_fd is None:
            raise ValueError("HostDirFileSource is closed")
        return self._root_fd

    @contextmanager
    def _open_parent_fd(self, rel_path: str) -> Iterator[tuple[int, str, str] | None]:
        parts = _split_clean_rel_parts(rel_path, allow_leading_slash=False)
        if not parts:
            yield None
            return
        canonical = "/".join(parts)
        dir_parts, leaf = parts[:-1], parts[-1]
        dir_fd: int | None = None
        try:
            root_fd = self._require_root_fd()
            dir_fd = _descend_dir_fd(root_fd, dir_parts)
        except (OSError, ValueError):
            yield None
            return
        try:
            yield dir_fd, leaf, canonical
        finally:
            try:
                os.close(dir_fd)
            except OSError:
                pass

    def list_artifact_files(self) -> tuple[str, ...]:
        """List relative paths of regular artifact-eligible files strictly via ``dir_fd``."""
        root_fd = self._require_root_fd()
        found: list[str] = []

        def _walk_fd(dir_fd: int, prefix: str) -> None:
            for name in sorted(os.listdir(dir_fd)):
                if name.startswith("."):
                    continue
                try:
                    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat_mod.S_ISLNK(st.st_mode):
                    continue
                rel = f"{prefix}/{name}" if prefix else name
                if stat_mod.S_ISDIR(st.st_mode):
                    try:
                        child_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
                    except OSError:
                        continue
                    try:
                        _walk_fd(child_fd, rel)
                    finally:
                        os.close(child_fd)
                elif stat_mod.S_ISREG(st.st_mode) and may_be_artifact(rel):
                    found.append(rel)

        _walk_fd(root_fd, "")
        return tuple(found)

    async def stat(self, paths: list[str]) -> dict[str, tuple[str, int]]:
        hits: dict[str, tuple[str, int]] = {}
        for req in paths:
            with self._open_parent_fd(req) as target:
                if target is None:
                    continue
                dir_fd, leaf, canonical = target
                if not may_be_artifact(canonical):
                    continue
                try:
                    st = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
                except OSError:
                    continue
                if not stat_mod.S_ISREG(st.st_mode):
                    continue
                hits[req] = (canonical, int(st.st_size))
        return hits

    async def read(self, path: str) -> bytes | None:
        with self._open_parent_fd(path) as target:
            if target is None:
                return None
            dir_fd, leaf, canonical = target
            if not may_be_artifact(canonical):
                return None
            try:
                file_fd = os.open(leaf, _FILE_OPEN_FLAGS, dir_fd=dir_fd)
            except OSError:
                return None
            try:
                st = os.fstat(file_fd)
                if not stat_mod.S_ISREG(st.st_mode) or st.st_size > MAX_HOST_FILE_BYTES:
                    os.close(file_fd)
                    return None
                with os.fdopen(file_fd, "rb") as fh:
                    data = fh.read(MAX_HOST_FILE_BYTES + 1)
                if len(data) > MAX_HOST_FILE_BYTES:
                    return None
                return data
            except Exception:
                try:
                    os.close(file_fd)
                except OSError:
                    pass
                return None


class ScopedMountFileSource:
    """Virtual ``FileSource`` mapping fixed mount prefixes (panel dir + optional ``_shared``) to open ``HostDirFileSource`` instances."""

    def __init__(self, mounts: dict[str, HostDirFileSource], *, primary_mount: str) -> None:
        self._mounts = mounts
        self._primary_mount = primary_mount

    def close(self) -> None:
        for src in self._mounts.values():
            src.close()

    def __enter__(self) -> ScopedMountFileSource:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _split_mount(self, rel_path: str) -> tuple[str, HostDirFileSource, str] | None:
        parts = _split_clean_rel_parts(rel_path, allow_leading_slash=False)
        if not parts or len(parts) < 2:
            return None
        mount, rest = parts[0], "/".join(parts[1:])
        src = self._mounts.get(mount)
        if src is None:
            return None
        return mount, src, rest

    def list_primary_artifact_files(self) -> tuple[str, ...]:
        primary = self._mounts.get(self._primary_mount)
        if primary is None:
            return ()
        return tuple(f"{self._primary_mount}/{p}" for p in primary.list_artifact_files())

    async def stat(self, paths: list[str]) -> dict[str, tuple[str, int]]:
        grouped: dict[str, list[tuple[str, str]]] = {}
        for req in paths:
            resolved = self._split_mount(req)
            if resolved is None:
                continue
            mount, _, rest = resolved
            grouped.setdefault(mount, []).append((req, rest))
        hits: dict[str, tuple[str, int]] = {}
        for mount, pairs in grouped.items():
            src = self._mounts[mount]
            sub_hits = await src.stat([rest for _, rest in pairs])
            for req, rest in pairs:
                hit = sub_hits.get(rest)
                if hit is not None:
                    canonical_rest, size = hit
                    hits[req] = (f"{mount}/{canonical_rest}", size)
        return hits

    async def read(self, path: str) -> bytes | None:
        resolved = self._split_mount(path)
        if resolved is None:
            return None
        _, src, rest = resolved
        return await src.read(rest)


def build_live_demo_html(*, data_key: str = "metrics", locale: str = "zh-CN") -> str:
    """Return a self-contained HTML monitor page polling realtime data with ETag/304 & grant renewal."""
    copy = _load_demo_copy(locale)
    lang = "en" if locale.lower().startswith("en") else "zh-CN"
    title_html = html_escape(copy["title"])
    waiting_html = html_escape(copy["waiting"])
    unavailable_js = json_str(copy["unavailable"])
    as_of_prefix_js = json_str(copy["dataAsOfPrefix"])
    request_failed_js = json_str(copy["requestFailed"])
    return f"""<!doctype html>
<html lang="{lang}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{title_html}</title>
  <style>
    :root {{
      color-scheme: light dark;
    }}
    body {{
      font-family: var(--font-ui, system-ui, -apple-system, sans-serif);
      background: var(--color-bg-page);
      color: var(--color-text-primary);
      margin: 0;
      padding: 24px;
    }}
    .card {{
      border: 1px solid var(--color-border-muted);
      background: var(--color-bg-card);
      border-radius: 10px;
      padding: 16px 20px;
      max-width: 720px;
    }}
    .meta {{
      font-size: 12px;
      color: var(--color-text-tertiary);
      margin-top: 6px;
    }}
    pre {{
      font-family: var(--font-mono, monospace);
      font-size: 12px;
      overflow-x: auto;
      margin-top: 12px;
    }}
  </style>
</head>
<body>
  <div class="card">
    <h1 style="font-size:16px;margin:0">{title_html}</h1>
    <div id="as-of" class="meta">{waiting_html}</div>
    <pre id="payload">{{}}</pre>
  </div>
  <script>
    (function () {{
      var KEY = {json_str(data_key)};
      var MSG_UNAVAILABLE = {unavailable_js};
      var MSG_AS_OF_PREFIX = {as_of_prefix_js};
      var MSG_REQUEST_FAILED = {request_failed_js};
      var etag = null;
      var dataBase = null;

      function inferDataBaseFromPath() {{
        var m = /^(.*?\\/api\\/v1\\/dalton\\/monitors\\/(?:g|public)\\/[^\\/]+)\\/v\\//.exec(location.pathname);
        return m ? (m[1] + '/data') : null;
      }}

      function resolveBase() {{
        if (window.__DALTON_MONITOR__ && window.__DALTON_MONITOR__.dataBase) {{
          dataBase = window.__DALTON_MONITOR__.dataBase;
        }} else if (!dataBase) {{
          dataBase = inferDataBaseFromPath();
        }}
        return dataBase;
      }}

      async function poll() {{
        var base = resolveBase();
        if (!base) return;
        var headers = {{}};
        if (etag) headers['If-None-Match'] = etag;
        try {{
          var resp = await fetch(base + '/' + encodeURIComponent(KEY), {{ headers: headers }});
          if (resp.status === 304) return;
          if (!resp.ok) {{
            document.getElementById('as-of').textContent = MSG_UNAVAILABLE + ' (' + resp.status + ')';
            return;
          }}
          etag = resp.headers.get('ETag') || etag;
          var body = await resp.json();
          document.getElementById('as-of').textContent = MSG_AS_OF_PREFIX + (body.as_of || '--');
          document.getElementById('payload').textContent = JSON.stringify(body.data, null, 2);
        }} catch (err) {{
          document.getElementById('as-of').textContent = MSG_REQUEST_FAILED;
        }}
      }}

      window.addEventListener('dalton:monitor-grant', function (ev) {{
        if (ev && ev.detail && ev.detail.dataBase) {{
          dataBase = ev.detail.dataBase;
        }}
      }});

      poll();
      setInterval(poll, 60000);
    }})();
  </script>
</body>
</html>
"""


def json_str(value: str) -> str:
    return json.dumps(value)
