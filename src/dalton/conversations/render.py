"""Per-company and industry-topic Markdown renderer for Dalton's conversation archive.

Rules:
- For each involved company `ticker` (that has a Dalton company workspace):
  writes `<workspace>/conversations/<date_et>.md`.
- For industry topics (cards with no ticker or multiple tickers):
  writes `research/topics/conversations/<date_et>.md` in the user's Home workspace.
- Private companies (`OpenAI`, `Anthropic`, etc.) stay in `entities[]` and never create a company workspace.
- Never uses the term "wiki" in rendered files; explicitly labels source type as `conversation`.
"""

from __future__ import annotations

import base64
from contextlib import AbstractAsyncContextManager
import hashlib
import logging
import os
import shlex
import zlib
from datetime import date
from pathlib import Path
import posixpath
from typing import Any, Protocol, runtime_checkable
from uuid import uuid4

from psycopg.rows import dict_row

from src.config.env import LOCAL_DEV_USER_ID
from src.dalton.conversations.search import format_conversation_locator
from src.dalton.integrations.lock_guard import assert_no_advisory_lock_held
from src.server.database.pool import get_db_connection
from src.server.database.workspace_file import bulk_upsert_files, delete_file_rows

logger = logging.getLogger(__name__)


class StaleDigestWriteError(RuntimeError):
    """Raised when a digest file/index publish is aborted because its version or lease is stale."""

    def __init__(
        self,
        message: str = "Conversation digest version or writer lease is stale",
        *,
        file_dirty: bool = False,
    ) -> None:
        super().__init__(message)
        self.file_dirty = bool(file_dirty)


@runtime_checkable
class DigestWriteGuard(Protocol):
    """Conditional publish fence checked before sandbox file writes and around DB index updates."""

    expected_version: int
    writer_gen: int

    async def verify_before_file_write(self, *, date_et: str) -> None: ...

    def mark_file_write_started(self, *, date_et: str) -> None: ...

    def atomic_db_index_tx(
        self, *, date_et: str
    ) -> AbstractAsyncContextManager[Any]: ...


_DIGEST_FENCE_STALE_EXIT = 42
_INLINE_DIGEST_B64_LIMIT = 65536
_STAGE_CHUNK_B64_LIMIT = 49152
# Optional override (used by tests); default None resolves to a permission-isolated
# server-side directory (0o700, backend/root-only) strictly outside the workspace,
# `_internal`, and `/tmp`.
_DIGEST_STAGE_ROOT: str | None = None
_DIGEST_DEFAULT_STAGE_ROOT = "/var/lib/dalton/digest-stage"
_DIGEST_STAGE_CHUNK_SCRIPT = (
    "import os, sys\n"
    "stage_dir, part_path, mode_flag, b64_chunk = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]\n"
    "stage_root = os.path.dirname(os.path.abspath(stage_dir))\n"
    "os.makedirs(stage_root, mode=0o700, exist_ok=True)\n"
    "try:\n"
    "    os.chmod(stage_root, 0o700)\n"
    "except OSError:\n"
    "    pass\n"
    "os.makedirs(stage_dir, mode=0o700, exist_ok=True)\n"
    "os.chmod(stage_dir, 0o700)\n"
    "flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if mode_flag == 'first' else os.O_APPEND)\n"
    "fd = os.open(part_path, flags, 0o600)\n"
    "with os.fdopen(fd, 'wb') as fh:\n"
    "    fh.write(b64_chunk.encode('ascii'))\n"
    "    fh.flush()\n"
    "    os.fsync(fh.fileno())\n"
)
_DIGEST_STAGE_FINISH_SCRIPT = (
    "import base64, os, sys, zlib\n"
    "stage_dir, part_path, stage_path = sys.argv[1], sys.argv[2], sys.argv[3]\n"
    "with open(part_path, 'rb') as pf:\n"
    "    raw = zlib.decompress(base64.b64decode(pf.read()))\n"
    "tmp_stage = f'{stage_path}.tmp.{os.getpid()}'\n"
    "fd = os.open(tmp_stage, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
    "try:\n"
    "    with os.fdopen(fd, 'wb') as fh:\n"
    "        fh.write(raw)\n"
    "        fh.flush()\n"
    "        os.fsync(fh.fileno())\n"
    "    os.replace(tmp_stage, stage_path)\n"
    "    try:\n"
    "        dfd = os.open(stage_dir, os.O_RDONLY)\n"
    "        try:\n"
    "            os.fsync(dfd)\n"
    "        finally:\n"
    "            os.close(dfd)\n"
    "    except OSError:\n"
    "        pass\n"
    "finally:\n"
    "    for p in (part_path, tmp_stage):\n"
    "        try:\n"
    "            os.unlink(p)\n"
    "        except FileNotFoundError:\n"
    "            pass\n"
)
_DIGEST_FENCE_SCRIPT = (
    "import base64, errno, fcntl, json, os, shutil, sys, zlib\n"
    "action, target, stage_dir, payload_spec = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]\n"
    "my_ver, my_gen = int(sys.argv[5]), int(sys.argv[6])\n"
    "parent = os.path.dirname(target) or '.'\n"
    "base = os.path.basename(target)\n"
    "os.makedirs(parent, exist_ok=True)\n"
    "stage_dir_abs = os.path.abspath(stage_dir)\n"
    "stage_root_abs = os.path.dirname(stage_dir_abs)\n"
    "os.makedirs(stage_root_abs, mode=0o700, exist_ok=True)\n"
    "try:\n"
    "    os.chmod(stage_root_abs, 0o700)\n"
    "except OSError:\n"
    "    pass\n"
    "os.makedirs(stage_dir_abs, mode=0o700, exist_ok=True)\n"
    "try:\n"
    "    os.chmod(stage_dir_abs, 0o700)\n"
    "except OSError:\n"
    "    pass\n"
    "lock_path = os.path.join(stage_dir_abs, '.digest-lock')\n"
    "gen_path = os.path.join(stage_dir_abs, '.digest-gen')\n"
    "legacy_gen_path = os.path.join(parent, f'.{base}.digest-gen')\n"
    "legacy_apply_prefix = f'.{base}.digest-apply.'\n"
    "legacy_tmp_prefix = f'.{base}.digest-tmp.'\n"
    "stage_path = payload_spec[5:] if payload_spec.startswith('file:') else ''\n"
    "def _unlink_quiet(p):\n"
    "    if not p:\n"
    "        return\n"
    "    try:\n"
    "        os.unlink(p)\n"
    "    except FileNotFoundError:\n"
    "        pass\n"
    "def _fsync_dir(d):\n"
    "    try:\n"
    "        dfd = os.open(d, os.O_RDONLY)\n"
    "        try:\n"
    "            os.fsync(dfd)\n"
    "        finally:\n"
    "            os.close(dfd)\n"
    "    except OSError:\n"
    "        pass\n"
    "def _is_in_stage_dir(p):\n"
    "    if not p:\n"
    "        return False\n"
    "    return os.path.dirname(os.path.abspath(p)) == stage_dir_abs\n"
    "def _read_gen_file(path):\n"
    "    if not os.path.exists(path):\n"
    "        return 0, 0, 'committed', ''\n"
    "    try:\n"
    "        raw = open(path, 'r', encoding='utf-8').read().strip()\n"
    "        if not raw:\n"
    "            return 0, 0, 'committed', ''\n"
    "        if raw.startswith('{'):\n"
    "            obj = json.loads(raw)\n"
    "            return (\n"
    "                int(obj.get('ver', 0)),\n"
    "                int(obj.get('gen', 0)),\n"
    "                str(obj.get('status') or 'committed'),\n"
    "                str(obj.get('action') or ''),\n"
    "            )\n"
    "        parts = raw.split()\n"
    "        if len(parts) >= 2:\n"
    "            return int(parts[0]), int(parts[1]), 'committed', ''\n"
    "    except Exception:\n"
    "        pass\n"
    "    return 0, 0, 'committed', ''\n"
    "def _read_gen():\n"
    "    v1, g1, st1, act1 = _read_gen_file(gen_path)\n"
    "    v2, g2, st2, act2 = _read_gen_file(legacy_gen_path)\n"
    "    if (v2, g2) > (v1, g1):\n"
    "        return v2, g2, st2, act2\n"
    "    return v1, g1, st1, act1\n"
    "def _write_gen(ver, gen, act, status):\n"
    "    gen_tmp = os.path.join(stage_dir_abs, f'.digest-gen.tmp.{os.getpid()}')\n"
    "    payload = json.dumps(\n"
    "        {'ver': ver, 'gen': gen, 'status': status, 'action': act},\n"
    "        separators=(',', ':'),\n"
    "    )\n"
    "    fd = os.open(gen_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
    "    try:\n"
    "        with os.fdopen(fd, 'w', encoding='utf-8') as gfh:\n"
    "            gfh.write(payload + '\\n')\n"
    "            gfh.flush()\n"
    "            os.fsync(gfh.fileno())\n"
    "        os.replace(gen_tmp, gen_path)\n"
    "        _fsync_dir(stage_dir_abs)\n"
    "    except Exception:\n"
    "        _unlink_quiet(gen_tmp)\n"
    "        raise\n"
    "def _match_workspace_owner(path):\n"
    "    if os.geteuid() != 0:\n"
    "        return\n"
    "    try:\n"
    "        st = os.stat(parent)\n"
    "        os.chown(path, st.st_uid, st.st_gid)\n"
    "        os.chmod(path, 0o644)\n"
    "    except OSError:\n"
    "        pass\n"
    "def _publish_staged_file(apply_tmp, src_bytes, src_stage):\n"
    "    try:\n"
    "        _match_workspace_owner(apply_tmp)\n"
    "        os.replace(apply_tmp, target)\n"
    "        _fsync_dir(parent)\n"
    "        _fsync_dir(stage_dir_abs)\n"
    "    except OSError as exc:\n"
    "        if exc.errno != errno.EXDEV:\n"
    "            _unlink_quiet(apply_tmp)\n"
    "            raise\n"
    "        _unlink_quiet(apply_tmp)\n"
    "        tfd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)\n"
    "        with os.fdopen(tfd, 'wb') as tfh:\n"
    "            if src_bytes is not None:\n"
    "                tfh.write(src_bytes)\n"
    "            else:\n"
    "                with open(src_stage, 'rb') as sfh:\n"
    "                    shutil.copyfileobj(sfh, tfh)\n"
    "            tfh.flush()\n"
    "            os.fsync(tfh.fileno())\n"
    "        _match_workspace_owner(target)\n"
    "        _fsync_dir(parent)\n"
    "def _materialize_bytes(data_bytes, ver, gen):\n"
    "    apply_tmp = os.path.join(stage_dir_abs, f'apply.{ver}.{gen}.{os.getpid()}')\n"
    "    try:\n"
    "        fd = os.open(apply_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
    "        with os.fdopen(fd, 'wb') as dfh:\n"
    "            dfh.write(data_bytes)\n"
    "            dfh.flush()\n"
    "            os.fsync(dfh.fileno())\n"
    "        _publish_staged_file(apply_tmp, data_bytes, None)\n"
    "    except Exception:\n"
    "        _unlink_quiet(apply_tmp)\n"
    "        raise\n"
    "def _materialize_file(src_stage, ver, gen):\n"
    "    apply_tmp = os.path.join(stage_dir_abs, f'apply.{ver}.{gen}.{os.getpid()}')\n"
    "    try:\n"
    "        fd = os.open(apply_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
    "        with open(src_stage, 'rb') as sfh, os.fdopen(fd, 'wb') as dfh:\n"
    "            shutil.copyfileobj(sfh, dfh)\n"
    "            dfh.flush()\n"
    "            os.fsync(dfh.fileno())\n"
    "        _publish_staged_file(apply_tmp, None, src_stage)\n"
    "    except Exception:\n"
    "        _unlink_quiet(apply_tmp)\n"
    "        raise\n"
    "def _reap_old_files(floor_ver, floor_gen, *, include_equal=True):\n"
    "    try:\n"
    "        names = os.listdir(stage_dir_abs)\n"
    "    except OSError:\n"
    "        names = []\n"
    "    for name in names:\n"
    "        if name.startswith('.digest-gen.tmp.'):\n"
    "            _unlink_quiet(os.path.join(stage_dir_abs, name))\n"
    "            continue\n"
    "        if not (name.startswith('stage.') or name.startswith('apply.')):\n"
    "            continue\n"
    "        parts = name.split('.')\n"
    "        if len(parts) < 4:\n"
    "            continue\n"
    "        try:\n"
    "            f_ver, f_gen = int(parts[1]), int(parts[2])\n"
    "        except ValueError:\n"
    "            continue\n"
    "        stale = (f_ver <= floor_ver or f_gen <= floor_gen) if include_equal else (f_ver < floor_ver or f_gen < floor_gen)\n"
    "        if stale:\n"
    "            _unlink_quiet(os.path.join(stage_dir_abs, name))\n"
    "    try:\n"
    "        pnames = os.listdir(parent)\n"
    "    except OSError:\n"
    "        pnames = []\n"
    "    for name in pnames:\n"
    "        if name.startswith(legacy_apply_prefix):\n"
    "            _unlink_quiet(os.path.join(parent, name))\n"
    "        elif name.startswith(legacy_tmp_prefix):\n"
    "            parts = name[len(legacy_tmp_prefix):].split('.')\n"
    "            if len(parts) >= 2:\n"
    "                try:\n"
    "                    f_ver, f_gen = int(parts[0]), int(parts[1])\n"
    "                    if f_ver <= floor_ver or f_gen <= floor_gen:\n"
    "                        _unlink_quiet(os.path.join(parent, name))\n"
    "                except ValueError:\n"
    "                    pass\n"
    "with open(lock_path, 'a+', encoding='utf-8') as lfh:\n"
    "    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)\n"
    "    try:\n"
    "        cur_ver, cur_gen, cur_status, cur_action = _read_gen()\n"
    "        if my_ver < cur_ver or my_gen < cur_gen:\n"
    "            if cur_status == 'pending' and cur_action == 'remove':\n"
    "                _unlink_quiet(target)\n"
    "                _fsync_dir(parent)\n"
    "            if _is_in_stage_dir(stage_path):\n"
    "                _unlink_quiet(stage_path)\n"
    "            _reap_old_files(cur_ver, cur_gen, include_equal=False)\n"
    "            sys.stdout.write('DIGEST_FENCE_STALE\\n')\n"
    "            sys.exit(42)\n"
    "        if action == 'write':\n"
    "            raw = None\n"
    "            if payload_spec.startswith('inline:'):\n"
    "                raw = zlib.decompress(base64.b64decode(payload_spec[7:].encode('ascii')))\n"
    "            elif stage_path:\n"
    "                if not _is_in_stage_dir(stage_path) or not os.path.exists(stage_path):\n"
    "                    raise FileNotFoundError(f'missing staged digest file: {stage_path}')\n"
    "            else:\n"
    "                raise ValueError('missing digest write payload')\n"
    "            _write_gen(my_ver, my_gen, 'write', 'pending')\n"
    "            if raw is not None:\n"
    "                _materialize_bytes(raw, my_ver, my_gen)\n"
    "            else:\n"
    "                _materialize_file(stage_path, my_ver, my_gen)\n"
    "            _write_gen(my_ver, my_gen, 'write', 'committed')\n"
    "            if _is_in_stage_dir(stage_path):\n"
    "                _unlink_quiet(stage_path)\n"
    "        elif action == 'remove':\n"
    "            _write_gen(my_ver, my_gen, 'remove', 'pending')\n"
    "            _unlink_quiet(target)\n"
    "            _fsync_dir(parent)\n"
    "            _write_gen(my_ver, my_gen, 'remove', 'committed')\n"
    "        else:\n"
    "            raise ValueError(f'unknown action: {action}')\n"
    "        _reap_old_files(my_ver, my_gen, include_equal=True)\n"
    "        sys.stdout.write('DIGEST_FENCE_OK\\n')\n"
    "    except SystemExit:\n"
    "        raise\n"
    "    except Exception:\n"
    "        if _is_in_stage_dir(stage_path):\n"
    "            _unlink_quiet(stage_path)\n"
    "        raise\n"
    "    finally:\n"
    "        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)\n"
)


def _digest_stage_dir(target_path: str, backend: Any = None) -> str:
    """Resolve a permission-isolated server-side staging & fence metadata directory.

    Always stays outside the workspace, ``_internal``, and ``/tmp``. Uses
    ``_DIGEST_STAGE_ROOT`` when overridden (tests), otherwise
    ``/var/lib/dalton/digest-stage/<hash>`` (created ``0o700`` by the backend/root
    process so unprivileged sandbox runtime code cannot read staged content).
    """
    _ = backend
    norm = posixpath.normpath(target_path)
    key = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
    if isinstance(_DIGEST_STAGE_ROOT, str) and _DIGEST_STAGE_ROOT.strip():
        return f"{_DIGEST_STAGE_ROOT.rstrip('/')}/{key}"
    return f"{_DIGEST_DEFAULT_STAGE_ROOT}/{key}"


def _resolve_sandbox_target_path(backend: Any, rel_path: str) -> str:
    if hasattr(backend, "normalize_path"):
        norm = backend.normalize_path(rel_path)
        if isinstance(norm, str) and norm:
            return norm
    return rel_path


async def _exec_digest_backend_cmd(backend: Any, cmd: str) -> int:
    """Execute a backend digest fence/stage command as root when backed by a real SandboxRuntime."""
    from ptc_agent.core.sandbox.runtime import SandboxRuntime

    sandbox = getattr(backend, "sandbox", None)
    runtime = getattr(sandbox, "runtime", None) if sandbox is not None else None
    if isinstance(runtime, SandboxRuntime):
        res = await runtime.exec_as_root(cmd, timeout=60)
        return int(getattr(res, "exit_code", 1) or 0)
    res = await backend.aexecute(cmd)
    return int(getattr(res, "exit_code", 1) or 0)


async def _stage_large_digest_backend_only(
    backend: Any,
    *,
    stage_dir: str,
    stage_path: str,
    md_bytes: bytes,
) -> None:
    """Stage a large digest payload strictly into the permission-isolated server directory.

    Never uploads through ``sandbox.runtime.upload_file`` and never writes to
    ``_internal``, ``/tmp``, or the workspace directory.
    """
    b64_payload = base64.b64encode(zlib.compress(md_bytes, level=6)).decode("ascii")
    part_path = f"{stage_path}.z64.part"
    chunks = [
        b64_payload[i : i + _STAGE_CHUNK_B64_LIMIT]
        for i in range(0, len(b64_payload), _STAGE_CHUNK_B64_LIMIT)
    ] or [""]
    for idx, chunk in enumerate(chunks):
        mode_flag = "first" if idx == 0 else "append"
        cmd = " ".join(
            [
                "python3",
                "-c",
                shlex.quote(_DIGEST_STAGE_CHUNK_SCRIPT),
                shlex.quote(stage_dir),
                shlex.quote(part_path),
                shlex.quote(mode_flag),
                shlex.quote(chunk),
            ]
        )
        exit_code = await _exec_digest_backend_cmd(backend, cmd)
        if exit_code != 0:
            raise RuntimeError(
                f"Failed to stage digest chunk {idx} into {stage_path} (exit_code={exit_code})"
            )
    finish_cmd = " ".join(
        [
            "python3",
            "-c",
            shlex.quote(_DIGEST_STAGE_FINISH_SCRIPT),
            shlex.quote(stage_dir),
            shlex.quote(part_path),
            shlex.quote(stage_path),
        ]
    )
    exit_code = await _exec_digest_backend_cmd(backend, finish_cmd)
    if exit_code != 0:
        raise RuntimeError(
            f"Failed to finalize staged digest payload into {stage_path} (exit_code={exit_code})"
        )


async def _atomic_fenced_publish_on_backend(
    backend: Any,
    *,
    action: str,
    target_path: str,
    stage_dir: str,
    payload_spec: str,
    expected_version: int,
    writer_gen: int,
    date_et: str,
    rel_path: str,
) -> None:
    cmd = " ".join(
        [
            "python3",
            "-c",
            shlex.quote(_DIGEST_FENCE_SCRIPT),
            shlex.quote(action),
            shlex.quote(target_path),
            shlex.quote(stage_dir),
            shlex.quote(payload_spec),
            str(int(expected_version)),
            str(int(writer_gen)),
        ]
    )
    exit_code = await _exec_digest_backend_cmd(backend, cmd)
    if exit_code == _DIGEST_FENCE_STALE_EXIT:
        raise StaleDigestWriteError(
            f"Aborted stale digest sandbox {action} for date_et={date_et} path={rel_path} "
            f"(version={expected_version}, writer_gen={writer_gen})",
            file_dirty=False,
        )
    if exit_code != 0:
        raise RuntimeError(
            f"Backend fenced digest {action} failed for {rel_path} (exit_code={exit_code})"
        )


def archive_owner_user_id() -> str:
    """Return the owner user ID for conversation archive billing and workspace rendering.

    With Supabase sign-in on, `DALTON_PM_USER_IDS` names the owner's account;
    falls back to `LOCAL_DEV_USER_ID` when unconfigured.
    """
    from src.dalton.settings import get_dalton_config

    pm_ids = [u for u in (get_dalton_config().pm_user_ids or []) if str(u).strip()]
    return str(pm_ids[0]).strip() if pm_ids else LOCAL_DEV_USER_ID


def company_conversation_path(date_et: str | date) -> str:
    """Return workspace-relative path `conversations/<date_et>.md` for a company workspace."""
    d_str = date_et.isoformat() if isinstance(date_et, date) else str(date_et)[:10]
    return f"conversations/{d_str}.md"


def topic_conversation_path(date_et: str | date) -> str:
    """Return Home-relative path `research/topics/conversations/<date_et>.md` for industry topics."""
    d_str = date_et.isoformat() if isinstance(date_et, date) else str(date_et)[:10]
    return f"research/topics/conversations/{d_str}.md"


def _card_display_seq(card: dict[str, Any]) -> int:
    seq_range = card.get("seq_range")
    if isinstance(seq_range, list) and seq_range:
        try:
            return max(int(x) for x in seq_range)
        except Exception:
            return 0
    return 0


def render_conversation_digest_md(
    cards: list[dict[str, Any]],
    *,
    date_et: str,
    ticker: str | None = None,
) -> str:
    """Render a chronological Markdown digest containing only cards, verbatim quotes, and `openclaw://` provenance."""
    title_target = f"{ticker.upper()} · {date_et}" if ticker else f"行业与跨公司讨论 · {date_et}"
    lines = [
        f"# 对话历史纪要（{title_target}）",
        "",
        "- **来源类型**：`conversation`（OpenClaw 对话历史库）",
        f"- **美东日期**：`{date_et}`",
        f"- **卡片数量**：{len(cards)}",
        "",
    ]

    ordered = sorted(
        cards,
        key=lambda c: (str(c.get("ts") or ""), _card_display_seq(c), str(c.get("card_id") or "")),
    )

    for idx, card in enumerate(ordered, start=1):
        c_type = str(card.get("type") or "opinion")
        claim = str(card.get("claim") or "").strip()
        topic = str(card.get("topic_label") or "").strip()
        cid = str(card.get("card_id") or "")
        speaker = card.get("speaker") if isinstance(card.get("speaker"), dict) else {}
        sp_name = str(speaker.get("name") or "Participant")
        sp_role = str(speaker.get("role") or card.get("speaker_role") or "participant")
        locator = format_conversation_locator(card)
        ts_str = str(card.get("ts") or "")
        quote_str = str(card.get("quote") or "").strip()
        conf = float(card.get("confidence", 0.8))

        header_suffix = f"（{topic}）" if topic else ""
        lines.append(f"## {idx}. [{c_type}] {claim}{header_suffix}")
        lines.append("")
        lines.append(f"- **卡片 ID**：`{cid}` · **来源类型**：`conversation` · **置信度**：`{conf:.2f}`")
        uploaded = speaker.get("uploaded_by") if isinstance(speaker.get("uploaded_by"), dict) else None
        if not isinstance(uploaded, dict) and isinstance(card.get("uploaded_by"), dict):
            uploaded = card.get("uploaded_by")
        if isinstance(uploaded, dict) and uploaded.get("name"):
            up_role = str(uploaded.get("role") or "participant")
            lines.append(
                f"- **观点作者**：{sp_name}（`{sp_role}`）· **上传者**：{uploaded.get('name')}（`{up_role}`）· **时间**：`{ts_str}`"
            )
        else:
            lines.append(f"- **说话人**：{sp_name}（`{sp_role}`）· **时间**：`{ts_str}`")

        tickers = [str(t).upper() for t in (card.get("tickers") or []) if str(t).strip()]
        entities = [str(e) for e in (card.get("entities") or []) if str(e).strip()]
        sectors = [str(s) for s in (card.get("sectors") or []) if str(s).strip()]
        meta_parts: list[str] = []
        if tickers:
            meta_parts.append(f"Tickers: `{', '.join(tickers)}`")
        if entities:
            meta_parts.append(f"Entities: `{', '.join(entities)}`")
        if sectors:
            meta_parts.append(f"Sectors: `{', '.join(sectors)}`")
        if meta_parts:
            lines.append("- **关联标的/实体**：" + " | ".join(meta_parts))

        all_figs = [f for f in (card.get("figures") or []) if isinstance(f, dict)]
        figs = [f for f in all_figs if f.get("metric") != "_verification"]
        flags = [f for f in all_figs if f.get("metric") == "_verification"]
        if flags:
            nums = "；".join(str(f.get("value") or "").removeprefix("unsupported:") for f in flags)
            lines.append(f"- **⚠ 核验**：卡片结论里有数字未被原话支持（{nums}），使用前回原话核对。")
        if figs:
            fig_strs = [
                f"`{f.get('metric')}` = `{f.get('value')}` {f.get('unit') or ''} ({f.get('period') or ''})".strip()
                for f in figs
            ]
            lines.append("- **关键数值**：" + "；".join(fig_strs))

        cited = [str(s) for s in (card.get("cited_sources") or []) if str(s).strip()]
        if cited:
            lines.append("- **引用资料**：" + "；".join(f"`{s}`" for s in cited))

        if card.get("supersedes"):
            lines.append(f"- **更正旧卡 (`supersedes`)**：`{card['supersedes']}`")

        lines.append(f"- **出处**：`{locator}`")
        lines.append("")
        lines.append(f"> 「{quote_str}」")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


_WORKSPACE_RENDER_ENV_KEYS: frozenset[str] = frozenset(
    {
        "SANDBOX_PROVIDER",
        "DOCKER_SANDBOX_IMAGE",
        "DOCKER_SANDBOX_DEV_MODE",
        "DOCKER_SANDBOX_HOST_DIR",
        "DOCKER_SANDBOX_VOLUMES",
        "DAYTONA_API_KEY",
        "DAYTONA_SERVER_URL",
        "E2B_API_KEY",
        "PTC_CONFIG_FILE",
    }
)


async def _resolve_workspace_backend(
    workspace_id: str,
    *,
    user_id: str | None = None,
) -> Any:
    """Resolve a pinned `SandboxBackend` for `workspace_id` via `WorkspaceManager`.

    Lazily initializes `WorkspaceManager` with SDK config when invoked from standalone CLI,
    preserving the caller's filtered environment across late config loads.
    """
    from ptc_agent.agent.backends.sandbox import SandboxBackend
    from ptc_agent.core.paths import SandboxLayout
    from src.server.database.workspace import get_workspace
    from src.server.services.workspace_manager import WorkspaceManager

    try:
        workspace_manager = WorkspaceManager.get_instance()
    except ValueError:
        from ptc_agent.config import ConfigContext, load_from_files
        from scripts.dalton import bridge_subprocess_env

        pre_load_env = dict(os.environ)
        try:
            agent_config = await load_from_files(context=ConfigContext.SDK)
        finally:
            bridge_subprocess_env.scrub_post_dotenv_import_env(
                os.environ,
                pre_load_env,
                extra_preserve_keys=_WORKSPACE_RENDER_ENV_KEYS,
            )
        workspace_manager = WorkspaceManager.get_instance(config=agent_config)

    assert_no_advisory_lock_held("conversations.get_session_for_workspace")
    session = await workspace_manager.get_session_for_workspace(
        str(workspace_id), user_id=user_id
    )
    if not hasattr(session, "sandbox") or session.sandbox is None:
        raise RuntimeError(f"Sandbox session unavailable for workspace {workspace_id}")
    row = await get_workspace(str(workspace_id)) or {}
    dir_name = row.get("dir_name")
    layout = SandboxLayout(session.sandbox.working_dir).for_workspace(dir_name)
    return SandboxBackend(session.sandbox, layout.workspace)


async def write_conversation_file_to_backend(
    workspace_id: str | None,
    rel_path: str,
    md_text: str,
    *,
    backend: Any = None,
    user_id: str | None = None,
    conn: Any = None,
    write_guard: DigestWriteGuard | None = None,
    date_et: str | None = None,
) -> str:
    """Write a rendered conversation Markdown file to `backend` and mirror to `workspace_files`,
    following `write_version_files_to_backend` in `src/dalton/knowledge/service.py`.

    Both the backend write and `workspace_files` upsert must succeed; failures raise so the
    caller can retry on the next run. When ``write_guard`` is supplied, version/lease ownership
    is atomically verified before touching the file and atomically fenced inside the DB index
    transaction so stale writers never overwrite a newer digest.
    """
    eff_backend = backend
    if eff_backend is None and workspace_id:
        eff_backend = await _resolve_workspace_backend(str(workspace_id), user_id=user_id)
    if eff_backend is None:
        raise RuntimeError(
            f"Cannot write conversation digest {rel_path}: no filesystem backend for workspace_id={workspace_id}"
        )

    assert_no_advisory_lock_held("conversations.write_digest_sandbox")
    eff_date = str(date_et or "")
    if write_guard is not None:
        if not hasattr(eff_backend, "aexecute"):
            raise RuntimeError(
                f"Backend {type(eff_backend).__name__} cannot atomically fence conversation digest "
                f"{rel_path}: no synchronous exec"
            )
        await write_guard.verify_before_file_write(date_et=eff_date)
        target_path = _resolve_sandbox_target_path(eff_backend, rel_path)
        stage_dir = _digest_stage_dir(target_path, backend=eff_backend)
        md_bytes_for_stage = md_text.encode("utf-8")
        inline_b64 = base64.b64encode(zlib.compress(md_bytes_for_stage, level=6)).decode("ascii")
        if len(inline_b64) <= _INLINE_DIGEST_B64_LIMIT:
            payload_spec = f"inline:{inline_b64}"
        else:
            stage_name = (
                f"stage.{int(write_guard.expected_version)}."
                f"{int(write_guard.writer_gen)}.{uuid4().hex[:8]}"
            )
            stage_path = f"{stage_dir}/{stage_name}"
            await _stage_large_digest_backend_only(
                eff_backend,
                stage_dir=stage_dir,
                stage_path=stage_path,
                md_bytes=md_bytes_for_stage,
            )
            payload_spec = f"file:{stage_path}"
        await _atomic_fenced_publish_on_backend(
            eff_backend,
            action="write",
            target_path=target_path,
            stage_dir=stage_dir,
            payload_spec=payload_spec,
            expected_version=int(write_guard.expected_version),
            writer_gen=int(write_guard.writer_gen),
            date_et=eff_date,
            rel_path=rel_path,
        )
        write_guard.mark_file_write_started(date_et=eff_date)
    else:
        if hasattr(eff_backend, "awrite_text"):
            wrote = await eff_backend.awrite_text(rel_path, md_text)
            if wrote is False:
                raise RuntimeError(f"Backend awrite_text failed for {rel_path}")
        elif hasattr(eff_backend, "awrite"):
            await eff_backend.awrite(rel_path, md_text)
        elif hasattr(eff_backend, "write"):
            eff_backend.write(rel_path, md_text)
        else:
            raise RuntimeError(
                f"Filesystem backend {type(eff_backend).__name__} does not support writing {rel_path}"
            )

    if workspace_id:
        md_bytes = md_text.encode("utf-8")
        md_sha = hashlib.sha256(md_bytes).hexdigest()
        file_name = Path(rel_path).name
        file_rows = [
            {
                "file_path": rel_path,
                "file_name": file_name,
                "file_size": len(md_bytes),
                "content_hash": md_sha,
                "content_text": md_text,
                "mime_type": "text/markdown",
                "is_binary": False,
                "kind": "file",
            }
        ]
        if write_guard is not None:
            async with write_guard.atomic_db_index_tx(date_et=eff_date) as tx_conn:
                await bulk_upsert_files(str(workspace_id), file_rows, conn=tx_conn)
        else:
            await bulk_upsert_files(str(workspace_id), file_rows, conn=conn)

    return rel_path


async def remove_conversation_file_from_backend(
    workspace_id: str | None,
    rel_path: str,
    *,
    backend: Any = None,
    user_id: str | None = None,
    conn: Any = None,
    write_guard: DigestWriteGuard | None = None,
    date_et: str | None = None,
) -> str:
    """Remove a stale conversation Markdown file from `backend` and delete its row in `workspace_files`."""
    eff_backend = backend
    if eff_backend is None and workspace_id:
        eff_backend = await _resolve_workspace_backend(str(workspace_id), user_id=user_id)
    if eff_backend is None:
        raise RuntimeError(
            f"Cannot remove conversation digest {rel_path}: no filesystem backend for workspace_id={workspace_id}"
        )

    # DALTON-HOOK(conversation-archive): `aexecute` is the retained synchronous
    # exec surface; `rm -f` deletes the digest file. The old `awrite_text("")`
    # fallback emptied the file while its row was deleted — a stale empty file
    # is worse than a failed delete, so no backend means an error.
    eff_date = str(date_et or "")
    if hasattr(eff_backend, "aexecute"):
        assert_no_advisory_lock_held("conversations.remove_digest_sandbox")
        target_path = _resolve_sandbox_target_path(eff_backend, rel_path)
        if write_guard is not None:
            await write_guard.verify_before_file_write(date_et=eff_date)
            stage_dir = _digest_stage_dir(target_path, backend=eff_backend)
            await _atomic_fenced_publish_on_backend(
                eff_backend,
                action="remove",
                target_path=target_path,
                stage_dir=stage_dir,
                payload_spec="",
                expected_version=int(write_guard.expected_version),
                writer_gen=int(write_guard.writer_gen),
                date_et=eff_date,
                rel_path=rel_path,
            )
            write_guard.mark_file_write_started(date_et=eff_date)
        else:
            res = await eff_backend.aexecute(f"rm -f {shlex.quote(target_path)}")
            if int(getattr(res, "exit_code", 1) or 0) != 0:
                raise RuntimeError(f"Backend rm -f failed for {rel_path}")
    else:
        raise RuntimeError(
            f"Backend cannot delete conversation digest {rel_path}: no synchronous exec"
        )

    if workspace_id:
        if write_guard is not None:
            async with write_guard.atomic_db_index_tx(date_et=eff_date) as tx_conn:
                await delete_file_rows(str(workspace_id), [rel_path], conn=tx_conn)
        else:
            await delete_file_rows(str(workspace_id), [rel_path], conn=conn)

    return rel_path


async def _resolve_workspace_map(
    user_id: str | None = None,
    conn: Any = None,
) -> tuple[dict[str, str], str | None]:
    """Return `(ticker_to_workspace_id, home_workspace_id)` from existing workspaces.

    Propagates DB query errors rather than swallowing them so rendering never marks dates
    complete on a broken DB lookup.
    """
    ticker_map: dict[str, str] = {}
    home_ws_id: str | None = None
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            if user_id is not None:
                await cur.execute(
                    """
                    SELECT workspace_id, name, layout_origin
                    FROM workspaces
                    WHERE status <> 'deleted' AND user_id = %s
                    """,
                    (user_id,),
                )
            else:
                await cur.execute(
                    """
                    SELECT workspace_id, name, layout_origin
                    FROM workspaces
                    WHERE status <> 'deleted'
                    """
                )
            rows = await cur.fetchall()
            for r in rows or []:
                ws_id = str(r["workspace_id"])
                name = str(r.get("name") or "").strip()
                if str(r.get("layout_origin") or "") == "home" or name.lower() == "home":
                    home_ws_id = ws_id
                elif name:
                    ticker_map[name.upper()] = ws_id

    if home_ws_id is None and user_id:
        from src.server.database.home_workspace import get_home_workspace_id

        home_ws_id = str(get_home_workspace_id(user_id))

    return ticker_map, home_ws_id


async def render_and_write_conversation_digests(
    cards: list[dict[str, Any]],
    *,
    target_dates: list[str | date] | None = None,
    user_id: str | None = None,
    backend_by_ticker: dict[str, Any] | None = None,
    backend_by_workspace_id: dict[str, Any] | None = None,
    home_backend: Any = None,
    ticker_to_workspace_id: dict[str, str] | None = None,
    home_workspace_id: str | None = None,
    conn: Any = None,
    write_guard: DigestWriteGuard | None = None,
) -> dict[str, Any]:
    """Group `cards` by `(ticker, date_et)` and industry topics, render Markdown, and write to workspaces.

    - Cards with `ticker` in `card.tickers` that have a company workspace ->
      `<ticker_workspace>/conversations/<date_et>.md`.
    - Cards whose `ticker` has no company workspace -> recorded in `unmapped_tickers` ("无工作区可写")
      and routed into Home workspace `research/topics/conversations/<date_et>.md` so no card is
      silently dropped.
    - Industry topic cards (`len(tickers) == 0` or `len(tickers) > 1`) ->
      Home workspace `research/topics/conversations/<date_et>.md`.
    - Records the actual written locations (`company` or `home`) on each card (`rendered_locations`),
      rewrites all active locations for a date,diffs historical `(workspace_id, path)` locations against
      the new active targets to clean up stale files in their actual historical workspaces, and only
      marks a date rendered after all its relevant locations have been updated.
    """
    eff_user_id = (
        str(user_id).strip()
        if user_id and str(user_id).strip()
        else archive_owner_user_id()
    )
    if ticker_to_workspace_id is None or home_workspace_id is None:
        db_ticker_map, db_home_id = await _resolve_workspace_map(user_id=eff_user_id, conn=conn)
        if ticker_to_workspace_id is None:
            ticker_to_workspace_id = db_ticker_map
        if home_workspace_id is None:
            home_workspace_id = db_home_id

    active_cards = [c for c in cards if str(c.get("status") or "active") == "active"]
    inactive_cards = [c for c in cards if str(c.get("status") or "active") != "active"]

    by_company_date: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_topic_date: dict[str, list[dict[str, Any]]] = {}
    topic_seen_card_keys: dict[str, set[str]] = {}
    unmapped_tickers: list[dict[str, Any]] = []
    unmapped_seen: set[tuple[str, str]] = set()
    planned_card_locations: dict[str, list[dict[str, Any]]] = {}
    cards_by_date: dict[str, list[dict[str, Any]]] = {}

    def _add_topic_card(d_et: str, card_obj: dict[str, Any]) -> None:
        ckey = str(card_obj.get("card_id") or card_obj.get("content_hash") or id(card_obj))
        seen = topic_seen_card_keys.setdefault(d_et, set())
        if ckey not in seen:
            seen.add(ckey)
            by_topic_date.setdefault(d_et, []).append(card_obj)

    def _loc_key(ws_id: str | None, path: str, target: str, ticker: str | None) -> tuple[str, str]:
        if ws_id:
            return (str(ws_id), str(path))
        fallback_ws = f"__ticker__:{ticker}" if ticker else f"__{target or 'home'}__"
        return (fallback_ws, str(path))

    for c in cards:
        d_et = str(c.get("date_et") or "")[:10]
        if d_et:
            cards_by_date.setdefault(d_et, []).append(c)

    for c in active_cards:
        date_et = str(c.get("date_et") or "")[:10]
        if not date_et:
            continue
        cid = str(c.get("card_id") or "")
        tickers = [str(t).strip().upper() for t in (c.get("tickers") or []) if str(t).strip()]
        has_unmapped = False
        locs_for_card: list[dict[str, Any]] = []
        for t in tickers:
            ws_id = (ticker_to_workspace_id or {}).get(t)
            backend = (backend_by_ticker or {}).get(t)
            if ws_id is None and backend is None:
                has_unmapped = True
                if (t, date_et) not in unmapped_seen:
                    unmapped_seen.add((t, date_et))
                    unmapped_tickers.append(
                        {
                            "ticker": t,
                            "date_et": date_et,
                            "status": "no_company_workspace",
                            "routed_to": topic_conversation_path(date_et),
                        }
                    )
            else:
                by_company_date.setdefault((t, date_et), []).append(c)
                locs_for_card.append(
                    {
                        "target": "company",
                        "ticker": t,
                        "workspace_id": ws_id,
                        "path": company_conversation_path(date_et),
                    }
                )
        if len(tickers) != 1 or has_unmapped:
            _add_topic_card(date_et, c)
            locs_for_card.append(
                {
                    "target": "home",
                    "ticker": None,
                    "workspace_id": home_workspace_id,
                    "path": topic_conversation_path(date_et),
                }
            )
        if cid:
            planned_card_locations[cid] = locs_for_card

    for c in inactive_cards:
        cid = str(c.get("card_id") or "")
        if cid:
            planned_card_locations[cid] = []

    all_dates: set[str] = set()
    if target_dates:
        for d in target_dates:
            d_str = d.isoformat() if isinstance(d, date) else str(d)[:10]
            if d_str:
                all_dates.add(d_str)
    for c in cards:
        d_str = str(c.get("date_et") or "")[:10]
        if d_str:
            all_dates.add(d_str)

    company_files_written: list[dict[str, Any]] = []
    topic_files_written: list[dict[str, Any]] = []
    removed_files: list[dict[str, Any]] = []
    rendered_dates: list[str] = []
    card_locations: dict[str, list[dict[str, Any]]] = {}

    # Process date by date so a date is only marked rendered after all its active and stale
    # locations (company workspaces and Home) have been rewritten or cleaned up.
    for date_et in sorted(all_dates):
        new_locations_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        date_company_tickers = sorted(
            t for (t, d_et) in by_company_date if d_et == date_et
        )
        for ticker in date_company_tickers:
            group = by_company_date[(ticker, date_et)]
            ws_id = (ticker_to_workspace_id or {}).get(ticker)
            backend = (
                (backend_by_workspace_id or {}).get(ws_id or "")
                or (backend_by_ticker or {}).get(ticker)
            )
            rel_path = company_conversation_path(date_et)
            md_text = render_conversation_digest_md(group, date_et=date_et, ticker=ticker)
            await write_conversation_file_to_backend(
                ws_id,
                rel_path,
                md_text,
                backend=backend,
                user_id=eff_user_id,
                conn=conn,
                write_guard=write_guard,
                date_et=date_et,
            )
            new_locations_by_key[_loc_key(ws_id, rel_path, "company", ticker)] = {
                "target": "company",
                "ticker": ticker,
                "workspace_id": ws_id,
                "path": rel_path,
            }
            company_files_written.append(
                {
                    "ticker": ticker,
                    "workspace_id": ws_id,
                    "date_et": date_et,
                    "path": rel_path,
                    "cards_count": len(group),
                }
            )

        if date_et in by_topic_date:
            group = by_topic_date[date_et]
            eff_home_backend = (
                (backend_by_workspace_id or {}).get(home_workspace_id or "")
                or home_backend
            )
            if home_workspace_id is None and eff_home_backend is None:
                raise RuntimeError(
                    f"Cannot write topic conversation digest for {date_et}: Home workspace/backend unavailable"
                )
            rel_path = topic_conversation_path(date_et)
            md_text = render_conversation_digest_md(group, date_et=date_et, ticker=None)
            await write_conversation_file_to_backend(
                home_workspace_id,
                rel_path,
                md_text,
                backend=eff_home_backend,
                user_id=eff_user_id,
                conn=conn,
                write_guard=write_guard,
                date_et=date_et,
            )
            new_locations_by_key[_loc_key(home_workspace_id, rel_path, "home", None)] = {
                "target": "home",
                "ticker": None,
                "workspace_id": home_workspace_id,
                "path": rel_path,
            }
            topic_files_written.append(
                {
                    "workspace_id": home_workspace_id,
                    "date_et": date_et,
                    "path": rel_path,
                    "cards_count": len(group),
                }
            )

        # Collect historical `(workspace_id, path)` locations for `date_et` from `rendered_locations`
        # (and fallback locations for legacy inactive cards without `rendered_locations`) and diff against `new_locations_by_key`.
        prev_locations_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for c in cards_by_date.get(date_et, []):
            prev_locs = c.get("rendered_locations")
            has_recorded_locs = False
            if isinstance(prev_locs, list):
                for loc in prev_locs:
                    if not isinstance(loc, dict):
                        continue
                    has_recorded_locs = True
                    raw_path = str(loc.get("path") or "").strip()
                    raw_target = str(loc.get("target") or "").strip()
                    loc_ticker = str(loc.get("ticker") or "").strip().upper() or None
                    is_home_loc = (
                        raw_target == "home"
                        or raw_path.startswith("research/topics/conversations/")
                    )
                    eff_target = "home" if is_home_loc else "company"
                    eff_path = raw_path or (
                        topic_conversation_path(date_et)
                        if is_home_loc
                        else company_conversation_path(date_et)
                    )
                    raw_ws = str(loc.get("workspace_id") or "").strip() or None
                    if raw_ws is None:
                        raw_ws = (
                            home_workspace_id
                            if is_home_loc
                            else (ticker_to_workspace_id or {}).get(loc_ticker or "")
                        )
                    if is_home_loc and raw_ws is None and home_backend is None:
                        continue
                    if not is_home_loc and raw_ws is None and (backend_by_ticker or {}).get(loc_ticker or "") is None:
                        continue
                    k = _loc_key(raw_ws, eff_path, eff_target, loc_ticker)
                    prev_locations_by_key.setdefault(
                        k,
                        {
                            "target": eff_target,
                            "ticker": loc_ticker,
                            "workspace_id": raw_ws,
                            "path": eff_path,
                        },
                    )

            if not has_recorded_locs and str(c.get("status") or "active") != "active":
                c_tickers = [str(t).strip().upper() for t in (c.get("tickers") or []) if str(t).strip()]
                c_has_unmapped = False
                for t in c_tickers:
                    ws_id = (ticker_to_workspace_id or {}).get(t)
                    backend = (backend_by_ticker or {}).get(t)
                    if ws_id is None and backend is None:
                        c_has_unmapped = True
                    else:
                        p = company_conversation_path(date_et)
                        k = _loc_key(ws_id, p, "company", t)
                        prev_locations_by_key.setdefault(
                            k,
                            {
                                "target": "company",
                                "ticker": t,
                                "workspace_id": ws_id,
                                "path": p,
                            },
                        )
                if len(c_tickers) != 1 or c_has_unmapped:
                    p = topic_conversation_path(date_et)
                    k = _loc_key(home_workspace_id, p, "home", None)
                    prev_locations_by_key.setdefault(
                        k,
                        {
                            "target": "home",
                            "ticker": None,
                            "workspace_id": home_workspace_id,
                            "path": p,
                        },
                    )

        stale_keys = [k for k in prev_locations_by_key if k not in new_locations_by_key]
        for k in stale_keys:
            stale_loc = prev_locations_by_key[k]
            stale_ws_id = stale_loc["workspace_id"]
            stale_path = stale_loc["path"]
            stale_ticker = stale_loc["ticker"]
            stale_target = stale_loc["target"]

            stale_backend = None
            if stale_ws_id and backend_by_workspace_id and stale_ws_id in backend_by_workspace_id:
                stale_backend = backend_by_workspace_id[stale_ws_id]
            elif stale_target == "home" and (stale_ws_id is None or stale_ws_id == home_workspace_id):
                stale_backend = home_backend
            elif stale_ws_id and backend_by_ticker and stale_ws_id in backend_by_ticker:
                stale_backend = backend_by_ticker[stale_ws_id]
            elif stale_ticker and backend_by_ticker and stale_ticker in backend_by_ticker:
                mapped_ws = (ticker_to_workspace_id or {}).get(stale_ticker)
                if stale_ws_id is None or mapped_ws == stale_ws_id or mapped_ws is None:
                    stale_backend = backend_by_ticker[stale_ticker]

            if stale_target == "home" and stale_ws_id is None and stale_backend is None:
                raise RuntimeError(
                    f"Cannot remove stale topic conversation digest for {date_et}: Home workspace/backend unavailable"
                )

            await remove_conversation_file_from_backend(
                stale_ws_id,
                stale_path,
                backend=stale_backend,
                user_id=eff_user_id,
                conn=conn,
                write_guard=write_guard,
                date_et=date_et,
            )
            rem_entry: dict[str, Any] = {
                "workspace_id": stale_ws_id,
                "date_et": date_et,
                "path": stale_path,
            }
            if stale_ticker:
                rem_entry["ticker"] = stale_ticker
            removed_files.append(rem_entry)

        for c in cards_by_date.get(date_et, []):
            cid = str(c.get("card_id") or "")
            locs = planned_card_locations.get(cid, [])
            c["rendered_locations"] = list(locs)
            if cid:
                card_locations[cid] = list(locs)

        rendered_dates.append(date_et)

    return {
        "company_files": company_files_written,
        "topic_files": topic_files_written,
        "removed_files": removed_files,
        "unmapped_tickers": unmapped_tickers,
        "rendered_dates": sorted(rendered_dates),
        "card_locations": card_locations,
    }
