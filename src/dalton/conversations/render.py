"""Per-company and industry-topic Markdown renderer for Dalton's conversation archive.

Rules:
- For each involved company `ticker` (that has a Dalton company workspace):
  writes `<workspace>/conversations/<date_et>.md`.
- For industry topics (cards with no ticker or multiple tickers):
  writes `research/topics/conversations/<date_et>.md` in the user's Home workspace.
- Private companies (e.g. `OpenAI`) stay in `entities[]` and never create a company workspace.
- Never uses the term "wiki" in rendered files; explicitly labels source type as `conversation`.
"""

from __future__ import annotations

import asyncio
import base64
from contextlib import AbstractAsyncContextManager
import fcntl
import hashlib
import json
import logging
import os
import shlex
import sys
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


_INLINE_DIGEST_B64_LIMIT = 65536
_PUBLISH_CHUNK_RAW_LIMIT = 36864
# Optional overrides (used by tests / deployment volume configuration); defaults resolve
# to fixed backend-controlled private directories under `var/dalton/digest-stage` and
# `var/dalton/digest-fence` (0o700, unreachable by any sandbox container/runtime).
_DIGEST_STAGE_ROOT: str | None = None
_DIGEST_FENCE_ROOT: str | None = None
_DIGEST_TARGET_STAGE_DIR: str | None = None

_SANDBOX_FENCE_EXIT_STALE = 42
_SANDBOX_FENCE_EXIT_VERIFY = 43


def _xor_stream(data: bytes, key: bytes) -> bytes:
    """Symmetric CTR-mode SHA-256 stream mask so chunked transfers never leave
    plaintext bytes on disk before the locked atomic publish commit step."""
    if not data:
        return b""
    out = bytearray()
    pos = 0
    ctr = 0
    total = len(data)
    while pos < total:
        blk = hashlib.sha256(key + ctr.to_bytes(8, "big")).digest()
        chunk = data[pos : pos + 32]
        n = len(chunk)
        x = int.from_bytes(chunk, "big") ^ int.from_bytes(blk[:n], "big")
        out.extend(x.to_bytes(n, "big"))
        pos += n
        ctr += 1
    return bytes(out)


_SANDBOX_FENCE_HELPERS = (
    "import fcntl, hashlib, json, os, stat, sys\n"
    "def _xor_stream(data, key):\n"
    "    if not data:\n"
    "        return b''\n"
    "    out = bytearray()\n"
    "    pos = 0\n"
    "    ctr = 0\n"
    "    total = len(data)\n"
    "    while pos < total:\n"
    "        blk = hashlib.sha256(key + ctr.to_bytes(8, 'big')).digest()\n"
    "        chunk = data[pos:pos + 32]\n"
    "        n = len(chunk)\n"
    "        x = int.from_bytes(chunk, 'big') ^ int.from_bytes(blk[:n], 'big')\n"
    "        out.extend(x.to_bytes(n, 'big'))\n"
    "        pos += n\n"
    "        ctr += 1\n"
    "    return bytes(out)\n"
    "def _canonical_target(target_p):\n"
    "    return os.path.realpath(os.path.abspath(target_p))\n"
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
    "def _fence_paths(target_p, fence_root=''):\n"
    "    canon_target = _canonical_target(target_p)\n"
    "    uid = os.getuid() if hasattr(os, 'getuid') else 0\n"
    "    if fence_root:\n"
    "        root = os.path.realpath(os.path.abspath(fence_root))\n"
    "    else:\n"
    "        home_dir = os.path.expanduser('~')\n"
    "        if home_dir and home_dir != '~':\n"
    "            root = os.path.join(os.path.realpath(home_dir), f'.dalton-digest-fence-{uid}')\n"
    "        else:\n"
    "            root = f'/var/tmp/.dalton-digest-fence-{uid}'\n"
    "    os.makedirs(root, mode=0o700, exist_ok=True)\n"
    "    key = hashlib.sha256(canon_target.encode('utf-8')).hexdigest()[:24]\n"
    "    fdir = os.path.join(root, key)\n"
    "    os.makedirs(fdir, mode=0o700, exist_ok=True)\n"
    "    return fdir, os.path.join(fdir, 'lock'), os.path.join(fdir, 'ver.json'), os.path.join(fdir, 'intent.json')\n"
    "def _read_fence_record(path):\n"
    "    if not os.path.exists(path):\n"
    "        return 0, 0\n"
    "    with open(path, 'r', encoding='utf-8') as vf:\n"
    "        raw = vf.read().strip()\n"
    "    if not raw:\n"
    "        raise ValueError(f'corrupt empty fence file: {path}')\n"
    "    obj = json.loads(raw)\n"
    "    if not isinstance(obj, dict):\n"
    "        raise ValueError(f'corrupt fence payload: {path}')\n"
    "    return int(obj.get('ver', 0)), int(obj.get('gen', 0))\n"
    "def _read_fence_watermark(ver_path, intent_path):\n"
    "    vv, vg = _read_fence_record(ver_path)\n"
    "    iv, ig = _read_fence_record(intent_path)\n"
    "    return max(vv, iv), max(vg, ig)\n"
    "def _write_fence_json(fdir, dest_path, payload):\n"
    "    vtmp = os.path.join(fdir, f'.{os.path.basename(dest_path)}.{os.getpid()}.tmp')\n"
    "    vfd = os.open(vtmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
    "    try:\n"
    "        with os.fdopen(vfd, 'w', encoding='utf-8') as vf:\n"
    "            vf.write(json.dumps(payload) + '\\n')\n"
    "            vf.flush()\n"
    "            os.fsync(vf.fileno())\n"
    "        os.replace(vtmp, dest_path)\n"
    "        _fsync_dir(fdir)\n"
    "    except Exception:\n"
    "        _unlink_quiet(vtmp)\n"
    "        raise\n"
    "def _write_fence_intent(fdir, intent_path, ver, gen, op):\n"
    "    _write_fence_json(fdir, intent_path, {'ver': int(ver), 'gen': int(gen), 'op': str(op), 'state': 'pending'})\n"
    "def _commit_fence_ver(fdir, ver_path, intent_path, ver, gen, op):\n"
    "    _write_fence_json(fdir, ver_path, {'ver': int(ver), 'gen': int(gen), 'op': str(op), 'state': 'committed'})\n"
    "    _unlink_quiet(intent_path)\n"
    "    _fsync_dir(fdir)\n"
    "def _finish_pending_remove_locked(target, fdir, ver_path, intent_path):\n"
    "    if not os.path.exists(intent_path):\n"
    "        return\n"
    "    try:\n"
    "        with open(intent_path, 'r', encoding='utf-8') as vf:\n"
    "            obj = json.loads(vf.read().strip())\n"
    "    except Exception:\n"
    "        return\n"
    "    if not isinstance(obj, dict) or obj.get('op') != 'remove' or obj.get('state') != 'pending':\n"
    "        return\n"
    "    iv, ig = int(obj.get('ver', 0)), int(obj.get('gen', 0))\n"
    "    vv, vg = _read_fence_record(ver_path)\n"
    "    if iv < vv or ig < vg:\n"
    "        return\n"
    "    _unlink_quiet(target)\n"
    "    _commit_fence_ver(fdir, ver_path, intent_path, iv, ig, 'remove')\n"
    "    parent = os.path.dirname(target) or '.'\n"
    "    if os.path.isdir(parent):\n"
    "        _fsync_dir(parent)\n"
    "def _reap_older_tmps(parent, base, my_ver, my_gen, keep_name=None):\n"
    "    prefix = f'.{base}.digest-publish.'\n"
    "    try:\n"
    "        for name in os.listdir(parent):\n"
    "            if not name.startswith(prefix) or name == keep_name:\n"
    "                continue\n"
    "            rest = name[len(prefix):].split('.')\n"
    "            if len(rest) >= 2:\n"
    "                try:\n"
    "                    tv, tg = int(rest[0]), int(rest[1])\n"
    "                    if tv > my_ver or tg > my_gen:\n"
    "                        continue\n"
    "                except ValueError:\n"
    "                    pass\n"
    "            _unlink_quiet(os.path.join(parent, name))\n"
    "    except OSError:\n"
    "        pass\n"
    "def _reap_older_staged(fdir, my_ver, my_gen, keep_name=None):\n"
    "    prefix = '.stage.'\n"
    "    try:\n"
    "        for name in os.listdir(fdir):\n"
    "            if not name.startswith(prefix) or name == keep_name:\n"
    "                continue\n"
    "            rest = name[len(prefix):].split('.')\n"
    "            if len(rest) >= 2:\n"
    "                try:\n"
    "                    tv, tg = int(rest[0]), int(rest[1])\n"
    "                    if tv > my_ver or tg > my_gen:\n"
    "                        continue\n"
    "                except ValueError:\n"
    "                    pass\n"
    "            _unlink_quiet(os.path.join(fdir, name))\n"
    "    except OSError:\n"
    "        pass\n"
    "def _pick_out_of_ws_stage_dir(fdir, parent, extra_stage_dir='', ws_root=''):\n"
    "    parent_real = os.path.realpath(os.path.abspath(parent))\n"
    "    parent_dev = os.stat(parent_real).st_dev\n"
    "    guards = [parent_real]\n"
    "    if os.path.basename(parent_real) == 'conversations':\n"
    "        guards.append(os.path.dirname(parent_real))\n"
    "    if ws_root:\n"
    "        guards.append(os.path.realpath(os.path.abspath(ws_root)))\n"
    "    def _outside(cand):\n"
    "        cr = os.path.realpath(os.path.abspath(cand))\n"
    "        for g in guards:\n"
    "            if g and (cr == g or cr.startswith(g + os.sep)):\n"
    "                return False\n"
    "        return True\n"
    "    uid = os.getuid() if hasattr(os, 'getuid') else 0\n"
    "    priv_name = f'.dalton-digest-stage-{uid}'\n"
    "    def _ensure_private_dir(base_cand, already_private=False):\n"
    "        if not os.path.isdir(base_cand):\n"
    "            os.makedirs(base_cand, mode=0o700, exist_ok=True)\n"
    "        if not _outside(base_cand):\n"
    "            return None\n"
    "        if os.stat(base_cand).st_dev != parent_dev:\n"
    "            return None\n"
    "        if already_private or os.path.basename(os.path.normpath(base_cand)) == priv_name:\n"
    "            priv_dir = base_cand\n"
    "        else:\n"
    "            priv_dir = os.path.join(base_cand, priv_name)\n"
    "            os.makedirs(priv_dir, mode=0o700, exist_ok=True)\n"
    "        lst = os.lstat(priv_dir)\n"
    "        if not stat.S_ISDIR(lst.st_mode) or stat.S_ISLNK(lst.st_mode):\n"
    "            return None\n"
    "        if hasattr(os, 'getuid') and lst.st_uid != uid:\n"
    "            return None\n"
    "        if (lst.st_mode & 0o077) != 0:\n"
    "            os.chmod(priv_dir, 0o700)\n"
    "            lst = os.lstat(priv_dir)\n"
    "            if not stat.S_ISDIR(lst.st_mode) or stat.S_ISLNK(lst.st_mode) or (lst.st_mode & 0o077) != 0:\n"
    "                return None\n"
    "        if not _outside(priv_dir) or lst.st_dev != parent_dev:\n"
    "            return None\n"
    "        return priv_dir\n"
    "    candidates = []\n"
    "    env_stage = os.environ.get('DALTON_DIGEST_TARGET_STAGE_DIR', '').strip()\n"
    "    if env_stage:\n"
    "        candidates.append((env_stage, False))\n"
    "    if extra_stage_dir:\n"
    "        candidates.append((extra_stage_dir, False))\n"
    "    candidates.append((fdir, True))\n"
    "    home_dir = os.path.expanduser('~')\n"
    "    if home_dir and home_dir != '~':\n"
    "        candidates.append((os.path.join(os.path.realpath(home_dir), priv_name), True))\n"
    "    for cand, already_priv in candidates:\n"
    "        try:\n"
    "            priv = _ensure_private_dir(cand, already_private=already_priv)\n"
    "            if priv is not None:\n"
    "                return priv\n"
    "        except OSError:\n"
    "            continue\n"
    "    sys.stdout.write(f'DIGEST_STAGE_DIR_UNAVAILABLE: {parent_real}\\n')\n"
    "    sys.exit(44)\n"
    "class _PostReplaceStaleError(Exception):\n"
    "    pass\n"
    "class _PostReplaceVerifyError(Exception):\n"
    "    pass\n"
    "def _restore_target_from_backup(target, had_prior, backup_path, parent):\n"
    "    try:\n"
    "        if had_prior and backup_path and os.path.exists(backup_path):\n"
    "            os.replace(backup_path, target)\n"
    "        elif not had_prior:\n"
    "            _unlink_quiet(target)\n"
    "        _fsync_dir(parent)\n"
    "    except OSError:\n"
    "        pass\n"
    "def _publish_bytes_locked(target, raw, expected_sha, my_ver, my_gen, fdir, ver_path, intent_path, extra_stage_dir='', ws_root=''):\n"
    "    target = _canonical_target(target)\n"
    "    parent = os.path.dirname(target) or '.'\n"
    "    base = os.path.basename(target)\n"
    "    if hashlib.sha256(raw).hexdigest() != expected_sha:\n"
    "        sys.stdout.write('DIGEST_VERIFY_FAILED_DIRTY\\n')\n"
    "        sys.exit(43)\n"
    "    os.makedirs(parent, exist_ok=True)\n"
    "    stage_parent = _pick_out_of_ws_stage_dir(fdir, parent, extra_stage_dir, ws_root)\n"
    "    pub_tmp = os.path.join(stage_parent, f'.pub.{my_ver}.{my_gen}.{os.getpid()}.tmp')\n"
    "    backup_path = None\n"
    "    had_prior = os.path.exists(target)\n"
    "    target_touched = False\n"
    "    try:\n"
    "        fd = os.open(pub_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n"
    "        with os.fdopen(fd, 'wb') as fh:\n"
    "            fh.write(raw)\n"
    "            fh.flush()\n"
    "            os.fsync(fh.fileno())\n"
    "        os.chmod(pub_tmp, 0o644)\n"
    "        if had_prior:\n"
    "            st_old = os.stat(target)\n"
    "            backup_mode = (st_old.st_mode & 0o777) or 0o644\n"
    "            with open(target, 'rb') as rf:\n"
    "                old_bytes = rf.read()\n"
    "            backup_path = os.path.join(stage_parent, f'.bak.{my_ver}.{my_gen}.{os.getpid()}.tmp')\n"
    "            bfd = os.open(backup_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n"
    "            with os.fdopen(bfd, 'wb') as bfh:\n"
    "                bfh.write(old_bytes)\n"
    "                bfh.flush()\n"
    "                os.fsync(bfh.fileno())\n"
    "            os.chmod(backup_path, backup_mode)\n"
    "        _write_fence_intent(fdir, intent_path, my_ver, my_gen, 'publish')\n"
    "        os.replace(pub_tmp, target)\n"
    "        target_touched = True\n"
    "        _fsync_dir(parent)\n"
    "        with open(target, 'rb') as vfh:\n"
    "            landed = vfh.read()\n"
    "        if hashlib.sha256(landed).hexdigest() != expected_sha:\n"
    "            raise _PostReplaceVerifyError('digest published file checksum mismatch')\n"
    "        post_ver, post_gen = _read_fence_watermark(ver_path, intent_path)\n"
    "        if my_ver < post_ver or my_gen < post_gen:\n"
    "            raise _PostReplaceStaleError('digest version superseded after replace')\n"
    "        _commit_fence_ver(fdir, ver_path, intent_path, my_ver, my_gen, 'publish')\n"
    "        _unlink_quiet(backup_path)\n"
    "        _reap_older_tmps(parent, base, my_ver, my_gen)\n"
    "        _reap_older_staged(fdir, my_ver, my_gen)\n"
    "    except _PostReplaceStaleError:\n"
    "        if target_touched:\n"
    "            _restore_target_from_backup(target, had_prior, backup_path, parent)\n"
    "        _unlink_quiet(pub_tmp)\n"
    "        _unlink_quiet(backup_path)\n"
    "        sys.stdout.write('DIGEST_STALE_DIRTY\\n')\n"
    "        sys.exit(42)\n"
    "    except _PostReplaceVerifyError:\n"
    "        if target_touched:\n"
    "            _restore_target_from_backup(target, had_prior, backup_path, parent)\n"
    "        _unlink_quiet(pub_tmp)\n"
    "        _unlink_quiet(backup_path)\n"
    "        sys.stdout.write('DIGEST_VERIFY_FAILED_DIRTY\\n')\n"
    "        sys.exit(43)\n"
    "    except BaseException:\n"
    "        if target_touched:\n"
    "            _restore_target_from_backup(target, had_prior, backup_path, parent)\n"
    "        _unlink_quiet(pub_tmp)\n"
    "        _unlink_quiet(backup_path)\n"
    "        raise\n"
)

_SANDBOX_PUBLISH_INLINE_SCRIPT = (
    "import base64, zlib\n"
    + _SANDBOX_FENCE_HELPERS
    + "target = _canonical_target(sys.argv[1])\n"
    "b64_zpayload, expected_sha = sys.argv[2], sys.argv[3]\n"
    "my_ver, my_gen = int(sys.argv[4]), int(sys.argv[5])\n"
    "fence_root = sys.argv[6] if len(sys.argv) > 6 else ''\n"
    "extra_stage_dir = sys.argv[7] if len(sys.argv) > 7 else ''\n"
    "ws_root = sys.argv[8] if len(sys.argv) > 8 else ''\n"
    "raw = zlib.decompress(base64.b64decode(b64_zpayload.encode('ascii')))\n"
    "fdir, lock_path, ver_path, intent_path = _fence_paths(target, fence_root)\n"
    "lfd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)\n"
    "try:\n"
    "    fcntl.flock(lfd, fcntl.LOCK_EX)\n"
    "    cur_ver, cur_gen = _read_fence_watermark(ver_path, intent_path)\n"
    "    if my_ver < cur_ver or my_gen < cur_gen:\n"
    "        _finish_pending_remove_locked(target, fdir, ver_path, intent_path)\n"
    "        sys.stdout.write('DIGEST_STALE_VERSION\\n')\n"
    "        sys.exit(42)\n"
    "    _publish_bytes_locked(target, raw, expected_sha, my_ver, my_gen, fdir, ver_path, intent_path, extra_stage_dir, ws_root)\n"
    "finally:\n"
    "    try:\n"
    "        fcntl.flock(lfd, fcntl.LOCK_UN)\n"
    "    finally:\n"
    "        os.close(lfd)\n"
    "sys.stdout.write('DIGEST_PUBLISH_OK\\n')\n"
)

_SANDBOX_PUBLISH_CHUNK_SCRIPT = (
    "import base64\n"
    + _SANDBOX_FENCE_HELPERS
    + "target = _canonical_target(sys.argv[1])\n"
    "stage_name, mode_flag, b64_cchunk = sys.argv[2], sys.argv[3], sys.argv[4]\n"
    "my_ver, my_gen = int(sys.argv[5]), int(sys.argv[6])\n"
    "fence_root = sys.argv[7] if len(sys.argv) > 7 else ''\n"
    "fdir, lock_path, ver_path, intent_path = _fence_paths(target, fence_root)\n"
    "stage_path = os.path.join(fdir, stage_name)\n"
    "cchunk = base64.b64decode(b64_cchunk.encode('ascii'))\n"
    "lfd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)\n"
    "try:\n"
    "    fcntl.flock(lfd, fcntl.LOCK_EX)\n"
    "    cur_ver, cur_gen = _read_fence_watermark(ver_path, intent_path)\n"
    "    if my_ver < cur_ver or my_gen < cur_gen:\n"
    "        _finish_pending_remove_locked(target, fdir, ver_path, intent_path)\n"
    "        _unlink_quiet(stage_path)\n"
    "        sys.stdout.write('DIGEST_STALE_VERSION\\n')\n"
    "        sys.exit(42)\n"
    "    flags = os.O_WRONLY | ((os.O_CREAT | os.O_EXCL) if mode_flag == 'first' else os.O_APPEND)\n"
    "    fd = os.open(stage_path, flags, 0o600)\n"
    "    with os.fdopen(fd, 'wb') as fh:\n"
    "        fh.write(cchunk)\n"
    "        fh.flush()\n"
    "        os.fsync(fh.fileno())\n"
    "finally:\n"
    "    try:\n"
    "        fcntl.flock(lfd, fcntl.LOCK_UN)\n"
    "    finally:\n"
    "        os.close(lfd)\n"
    "sys.stdout.write('DIGEST_CHUNK_OK\\n')\n"
)

_SANDBOX_PUBLISH_COMMIT_SCRIPT = (
    "import base64\n"
    + _SANDBOX_FENCE_HELPERS
    + "target = _canonical_target(sys.argv[1])\n"
    "stage_name, expected_sha, b64_key = sys.argv[2], sys.argv[3], sys.argv[4]\n"
    "my_ver, my_gen = int(sys.argv[5]), int(sys.argv[6])\n"
    "fence_root = sys.argv[7] if len(sys.argv) > 7 else ''\n"
    "extra_stage_dir = sys.argv[8] if len(sys.argv) > 8 else ''\n"
    "ws_root = sys.argv[9] if len(sys.argv) > 9 else ''\n"
    "enc_key = base64.b64decode(b64_key.encode('ascii'))\n"
    "fdir, lock_path, ver_path, intent_path = _fence_paths(target, fence_root)\n"
    "stage_path = os.path.join(fdir, stage_name)\n"
    "lfd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)\n"
    "try:\n"
    "    fcntl.flock(lfd, fcntl.LOCK_EX)\n"
    "    cur_ver, cur_gen = _read_fence_watermark(ver_path, intent_path)\n"
    "    if my_ver < cur_ver or my_gen < cur_gen:\n"
    "        _finish_pending_remove_locked(target, fdir, ver_path, intent_path)\n"
    "        _unlink_quiet(stage_path)\n"
    "        sys.stdout.write('DIGEST_STALE_VERSION\\n')\n"
    "        sys.exit(42)\n"
    "    with open(stage_path, 'rb') as sfh:\n"
    "        cipher_bytes = sfh.read()\n"
    "    raw = _xor_stream(cipher_bytes, enc_key)\n"
    "    _publish_bytes_locked(target, raw, expected_sha, my_ver, my_gen, fdir, ver_path, intent_path, extra_stage_dir, ws_root)\n"
    "    _unlink_quiet(stage_path)\n"
    "except SystemExit:\n"
    "    _unlink_quiet(stage_path)\n"
    "    raise\n"
    "except Exception:\n"
    "    _unlink_quiet(stage_path)\n"
    "    raise\n"
    "finally:\n"
    "    try:\n"
    "        fcntl.flock(lfd, fcntl.LOCK_UN)\n"
    "    finally:\n"
    "        os.close(lfd)\n"
    "sys.stdout.write('DIGEST_PUBLISH_OK\\n')\n"
)

_HOST_PUBLISH_FROM_STAGE_SCRIPT = (
    _SANDBOX_FENCE_HELPERS
    + "target = _canonical_target(sys.argv[1])\n"
    "stage_path, expected_sha = sys.argv[2], sys.argv[3]\n"
    "my_ver, my_gen = int(sys.argv[4]), int(sys.argv[5])\n"
    "fence_root = sys.argv[6] if len(sys.argv) > 6 else ''\n"
    "extra_stage_dir = sys.argv[7] if len(sys.argv) > 7 else ''\n"
    "ws_root = sys.argv[8] if len(sys.argv) > 8 else ''\n"
    "fdir, lock_path, ver_path, intent_path = _fence_paths(target, fence_root)\n"
    "lfd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)\n"
    "try:\n"
    "    fcntl.flock(lfd, fcntl.LOCK_EX)\n"
    "    cur_ver, cur_gen = _read_fence_watermark(ver_path, intent_path)\n"
    "    if my_ver < cur_ver or my_gen < cur_gen:\n"
    "        _finish_pending_remove_locked(target, fdir, ver_path, intent_path)\n"
    "        sys.stdout.write('DIGEST_STALE_VERSION\\n')\n"
    "        sys.exit(42)\n"
    "    with open(stage_path, 'rb') as sfh:\n"
    "        raw = sfh.read()\n"
    "    _publish_bytes_locked(target, raw, expected_sha, my_ver, my_gen, fdir, ver_path, intent_path, extra_stage_dir, ws_root)\n"
    "finally:\n"
    "    try:\n"
    "        fcntl.flock(lfd, fcntl.LOCK_UN)\n"
    "    finally:\n"
    "        os.close(lfd)\n"
    "sys.stdout.write('DIGEST_PUBLISH_OK\\n')\n"
)

_SANDBOX_REMOVE_SCRIPT = (
    _SANDBOX_FENCE_HELPERS
    + "target = _canonical_target(sys.argv[1])\n"
    "my_ver, my_gen = int(sys.argv[2]), int(sys.argv[3])\n"
    "fence_root = sys.argv[4] if len(sys.argv) > 4 else ''\n"
    "parent = os.path.dirname(target) or '.'\n"
    "base = os.path.basename(target)\n"
    "fdir, lock_path, ver_path, intent_path = _fence_paths(target, fence_root)\n"
    "lfd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)\n"
    "try:\n"
    "    fcntl.flock(lfd, fcntl.LOCK_EX)\n"
    "    cur_ver, cur_gen = _read_fence_watermark(ver_path, intent_path)\n"
    "    if my_ver < cur_ver or my_gen < cur_gen:\n"
    "        _finish_pending_remove_locked(target, fdir, ver_path, intent_path)\n"
    "        sys.stdout.write('DIGEST_STALE_VERSION\\n')\n"
    "        sys.exit(42)\n"
    "    _write_fence_intent(fdir, intent_path, my_ver, my_gen, 'remove')\n"
    "    _unlink_quiet(target)\n"
    "    _commit_fence_ver(fdir, ver_path, intent_path, my_ver, my_gen, 'remove')\n"
    "    _reap_older_staged(fdir, my_ver, my_gen)\n"
    "    if os.path.isdir(parent):\n"
    "        _reap_older_tmps(parent, base, my_ver, my_gen)\n"
    "        _fsync_dir(parent)\n"
    "finally:\n"
    "    try:\n"
    "        fcntl.flock(lfd, fcntl.LOCK_UN)\n"
    "    finally:\n"
    "        os.close(lfd)\n"
    "sys.stdout.write('DIGEST_REMOVE_OK\\n')\n"
)


def _digest_stage_root() -> str:
    """Resolve backend-controlled private staging root under ``var/dalton/digest-stage``."""
    if isinstance(_DIGEST_STAGE_ROOT, str) and _DIGEST_STAGE_ROOT.strip():
        return os.path.realpath(os.path.abspath(_DIGEST_STAGE_ROOT.rstrip("/")))
    env_var_dir = os.getenv("DALTON_BACKEND_VAR_DIR", "").strip()
    if env_var_dir:
        return os.path.realpath(os.path.abspath(f"{env_var_dir.rstrip('/')}/digest-stage"))
    from src.dalton.settings import REPO_ROOT

    return os.path.realpath(os.path.abspath(str(REPO_ROOT / "var" / "dalton" / "digest-stage")))


def _digest_fence_root() -> str:
    """Resolve the fixed backend-controlled private lock & watermark root.

    Fixed under ``<REPO_ROOT>/var/dalton/digest-fence`` independent of both
    ``TMPDIR`` and ``DALTON_BACKEND_VAR_DIR`` so two backend processes operating
    on the same formal target always share ONE canonical lock directory.
    """
    if isinstance(_DIGEST_FENCE_ROOT, str) and _DIGEST_FENCE_ROOT.strip():
        return os.path.realpath(os.path.abspath(_DIGEST_FENCE_ROOT.rstrip("/")))
    from src.dalton.settings import REPO_ROOT

    return os.path.realpath(os.path.abspath(str(REPO_ROOT / "var" / "dalton" / "digest-fence")))


def _digest_target_stage_dir() -> str:
    """Optional volume-local out-of-workspace private staging directory override."""
    if isinstance(_DIGEST_TARGET_STAGE_DIR, str) and _DIGEST_TARGET_STAGE_DIR.strip():
        return _DIGEST_TARGET_STAGE_DIR.strip()
    return os.getenv("DALTON_DIGEST_TARGET_STAGE_DIR", "").strip()


def _is_remote_sandbox_runtime(backend: Any) -> bool:
    sandbox = getattr(backend, "sandbox", None)
    runtime = getattr(sandbox, "runtime", None) if sandbox is not None else None
    if runtime is None:
        return False
    cls_name = type(runtime).__name__
    if cls_name == "LocalRuntime":
        return False
    if cls_name == "DockerRuntime" and getattr(runtime, "_dev_mode", False):
        return False
    return cls_name in {"SSHRuntime", "DockerRuntime", "DaytonaRuntime", "E2BRuntime"}


def _sandbox_workspace_root(backend: Any) -> str:
    sandbox = getattr(backend, "sandbox", None)
    if sandbox is not None:
        runtime = getattr(sandbox, "runtime", None)
        if runtime is not None and getattr(runtime, "_dev_mode", False):
            hwd = getattr(runtime, "_host_work_dir", None)
            if isinstance(hwd, str) and hwd.strip():
                return hwd.strip()
        wd = getattr(sandbox, "working_dir", None) or getattr(sandbox, "_work_dir", None)
        if isinstance(wd, str) and wd.strip():
            return wd.strip()
    return ""


def _digest_stage_dir(
    target_path: str,
    backend: Any = None,
    *,
    workspace_id: str | None = None,
) -> str:
    """Resolve a backend-controlled private staging directory keyed by canonical target path."""
    host_bind = _resolve_host_bind_mount_target(backend, target_path) if backend is not None else None
    if host_bind is not None:
        norm = os.path.realpath(os.path.abspath(host_bind))
    elif backend is None or not _is_remote_sandbox_runtime(backend):
        norm = os.path.realpath(os.path.abspath(target_path))
    else:
        norm = posixpath.normpath(target_path)
    key_input = f"{workspace_id}:{norm}" if workspace_id else norm
    key = hashlib.sha256(key_input.encode("utf-8")).hexdigest()[:24]
    return f"{_digest_stage_root()}/{key}"


def _fsync_dir_local(path: str) -> None:
    try:
        dfd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _unlink_quiet_local(path: str) -> None:
    if not path:
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _ensure_backend_stage_dir(stage_dir: str) -> str:
    stage_dir_abs = os.path.abspath(stage_dir)
    stage_root_abs = os.path.dirname(stage_dir_abs)
    os.makedirs(stage_root_abs, mode=0o700, exist_ok=True)
    try:
        os.chmod(stage_root_abs, 0o700)
    except OSError:
        pass
    os.makedirs(stage_dir_abs, mode=0o700, exist_ok=True)
    os.chmod(stage_dir_abs, 0o700)
    return stage_dir_abs


def _local_fence_paths(canon_target: str) -> tuple[str, str, str, str]:
    """Resolve the single canonical lock & version-state directory under ``_digest_fence_root()``."""
    root = _digest_fence_root()
    os.makedirs(root, mode=0o700, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    key = hashlib.sha256(canon_target.encode("utf-8")).hexdigest()[:24]
    fdir = os.path.join(root, key)
    os.makedirs(fdir, mode=0o700, exist_ok=True)
    os.chmod(fdir, 0o700)
    return (
        fdir,
        os.path.join(fdir, "lock"),
        os.path.join(fdir, "ver.json"),
        os.path.join(fdir, "intent.json"),
    )


def _read_fence_record_local(path: str) -> tuple[int, int, str, str]:
    if not os.path.exists(path):
        return 0, 0, "", ""
    raw = Path(path).read_text(encoding="utf-8").strip()
    if not raw:
        raise ValueError(f"corrupt empty fence file: {path}")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError(f"corrupt fence payload: {path}")
    return (
        int(obj.get("ver", 0)),
        int(obj.get("gen", 0)),
        str(obj.get("op") or ""),
        str(obj.get("state") or ""),
    )


def _write_fence_intent_local(
    fdir: str,
    intent_path: str,
    ver: int,
    gen: int,
    op: str,
) -> None:
    vtmp = os.path.join(fdir, f".intent.json.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    payload = json.dumps(
        {"ver": int(ver), "gen": int(gen), "op": str(op), "state": "pending"},
        separators=(",", ":"),
    )
    fd = os.open(vtmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(vtmp, intent_path)
        _fsync_dir_local(fdir)
    except Exception:
        _unlink_quiet_local(vtmp)
        raise


def _precheck_and_mark_local_fence(
    raw_target: str,
    *,
    my_ver: int,
    my_gen: int,
    action: str,
) -> tuple[str, str, int, int, bool, bool]:
    """Acquire the single canonical target fence lock, check ``(ver.json, intent.json)``,
    and record pending intent when not stale.

    Returns ``(locked_target, fdir, cur_ver, cur_gen, is_stale, pending_remove)``.
    """
    locked_target = os.path.realpath(os.path.abspath(raw_target))
    fdir, lock_path, ver_path, intent_path = _local_fence_paths(locked_target)
    lfd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        try:
            vv, vg, _vop, _vstate = _read_fence_record_local(ver_path)
            iv, ig, iop, istate = _read_fence_record_local(intent_path)
            cur_ver, cur_gen = max(vv, iv), max(vg, ig)
            if my_ver < cur_ver or my_gen < cur_gen:
                pending_remove = (
                    iop == "remove"
                    and istate == "pending"
                    and iv >= vv
                    and ig >= vg
                )
                return locked_target, fdir, cur_ver, cur_gen, True, pending_remove
            _write_fence_intent_local(
                fdir,
                intent_path,
                my_ver,
                my_gen,
                "publish" if action == "write" else "remove",
            )
            return locked_target, fdir, cur_ver, cur_gen, False, False
        finally:
            fcntl.flock(lfd, fcntl.LOCK_UN)
    finally:
        os.close(lfd)


def _stage_digest_in_backend_storage(
    stage_dir_abs: str,
    *,
    expected_version: int,
    writer_gen: int,
    md_bytes: bytes,
) -> str:
    """Persist final digest bytes strictly inside backend-controlled private storage."""
    stage_name = f"stage.{int(expected_version)}.{int(writer_gen)}.{uuid4().hex[:8]}"
    stage_path = os.path.join(stage_dir_abs, stage_name)
    tmp_stage = f"{stage_path}.tmp.{os.getpid()}"
    fd = os.open(tmp_stage, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(md_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_stage, stage_path)
        _fsync_dir_local(stage_dir_abs)
    except Exception:
        _unlink_quiet_local(tmp_stage)
        raise
    return stage_path


def _reap_backend_stage_files(
    stage_dir_abs: str,
    floor_ver: int,
    floor_gen: int,
    *,
    include_equal: bool = True,
) -> None:
    try:
        names = os.listdir(stage_dir_abs)
    except OSError:
        return
    for name in names:
        if not name.startswith("stage."):
            continue
        parts = name.split(".")
        if len(parts) < 4:
            continue
        try:
            f_ver, f_gen = int(parts[1]), int(parts[2])
        except ValueError:
            continue
        stale = (
            (f_ver <= floor_ver or f_gen <= floor_gen)
            if include_equal
            else (f_ver < floor_ver or f_gen < floor_gen)
        )
        if stale:
            _unlink_quiet_local(os.path.join(stage_dir_abs, name))


def _resolve_sandbox_target_path(backend: Any, rel_path: str) -> str:
    if hasattr(backend, "normalize_path"):
        norm = backend.normalize_path(rel_path)
        if isinstance(norm, str) and norm:
            return norm
    return rel_path


async def _exec_digest_sandbox_cmd(backend: Any, cmd: str) -> tuple[int, str]:
    """Execute a publish/remove command on the workspace backend."""
    res = await backend.aexecute(cmd)
    exit_code = int(getattr(res, "exit_code", 1) or 0)
    output = str(getattr(res, "output", "") or "")
    return exit_code, output


_HOST_PUBLISHER_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE")


def _resolve_host_bind_mount_target(backend: Any, target_path: str) -> str | None:
    """Resolve the host path when ``backend`` wraps a Docker bind-mount runtime.

    In Docker bind-mount mode (``_dev_mode=True`` + ``_host_work_dir``), routing
    publish/remove through an isolated host publisher subprocess avoids both
    cross-device ``EXDEV`` between container ``/tmp`` and the bind mount and
    ``DockerRuntime._host_write``'s in-place ``open(..., 'wb')`` truncation.
    """
    sandbox = getattr(backend, "sandbox", None)
    runtime = getattr(sandbox, "runtime", None) if sandbox is not None else None
    if runtime is None or not getattr(runtime, "_dev_mode", False):
        return None
    host_work_dir = getattr(runtime, "_host_work_dir", None)
    host_resolve = getattr(runtime, "_host_resolve", None)
    if not isinstance(host_work_dir, str) or not host_work_dir.strip() or not callable(host_resolve):
        return None
    resolved = host_resolve(target_path)
    return str(resolved) if isinstance(resolved, str) and resolved else None


async def _exec_isolated_host_publisher(script: str, args: list[str]) -> tuple[int, str]:
    """Run an isolated host publisher subprocess with a minimal clean environment."""
    clean_env = {k: os.environ[k] for k in _HOST_PUBLISHER_ENV_KEYS if os.environ.get(k)}
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=clean_env,
        start_new_session=True,
    )
    out_b, err_b = await proc.communicate()
    exit_code = int(proc.returncode or 0)
    output = (out_b + err_b).decode("utf-8", errors="replace")
    return exit_code, output


def _raise_for_publish_outcome(
    exit_code: int,
    output: str,
    *,
    action: str,
    rel_path: str,
    expected_version: int,
    writer_gen: int,
) -> None:
    if "DIGEST_STALE_DIRTY" in output:
        raise StaleDigestWriteError(
            f"Target-side fence detected stale {action} after replace and restored prior file for {rel_path} "
            f"(version={expected_version}, writer_gen={writer_gen})",
            file_dirty=True,
        )
    if "DIGEST_VERIFY_FAILED_DIRTY" in output or exit_code == _SANDBOX_FENCE_EXIT_VERIFY:
        raise StaleDigestWriteError(
            f"Target-side publish checksum verification failed and restored prior file for {rel_path} "
            f"(version={expected_version}, writer_gen={writer_gen})",
            file_dirty=True,
        )
    if exit_code == _SANDBOX_FENCE_EXIT_STALE or "DIGEST_STALE_VERSION" in output:
        raise StaleDigestWriteError(
            f"Sandbox target-side fence rejected stale digest {action} for {rel_path} "
            f"(version={expected_version}, writer_gen={writer_gen})",
            file_dirty=False,
        )
    if exit_code == 44 or "DIGEST_STAGE_DIR_UNAVAILABLE" in output:
        raise RuntimeError(
            f"DIGEST_STAGE_DIR_UNAVAILABLE: no same-filesystem out-of-workspace staging directory "
            f"for {rel_path} during {action}"
        )
    if exit_code != 0:
        raise RuntimeError(
            f"Atomic digest {action} failed for {rel_path} (exit_code={exit_code}): {output.strip()[-300:]}"
        )


async def _publish_final_bytes_to_sandbox(
    backend: Any,
    *,
    target_path: str,
    md_bytes: bytes,
    expected_version: int,
    writer_gen: int,
    rel_path: str,
    stage_path: str | None = None,
    stage_dir_abs: str | None = None,
) -> None:
    """Publish ONLY the final digest content inside one target-side lock with zero workspace temp files.

    - Never calls ``aupload_files`` / ``upload_file`` onto the formal path (which writes
      ``.<name>.la-*`` temp files inside the workspace on Local/SSH or truncates the formal
      file in place on Docker bind-mount).
    - Stages outside the workspace (backend private ``stage_dir_abs`` or target private
      fence directory ``fdir``), checks version + SHA-256 + replaces atomically via
      ``os.replace`` inside ONE ``fcntl.flock``, and restores the prior formal file with
      ``file_dirty=True`` on stale-after-replace or checksum verification failure.
    """
    expected_sha = hashlib.sha256(md_bytes).hexdigest()
    ver_arg = str(int(expected_version))
    gen_arg = str(int(writer_gen))
    ws_root_arg = _sandbox_workspace_root(backend)
    target_stage_override = _digest_target_stage_dir()

    host_bind_target = _resolve_host_bind_mount_target(backend, target_path)
    if host_bind_target is not None and stage_path:
        fence_root_arg = _digest_fence_root()
        extra_stage_arg = target_stage_override or stage_dir_abs or ""
        exit_code, output = await _exec_isolated_host_publisher(
            _HOST_PUBLISH_FROM_STAGE_SCRIPT,
            [
                host_bind_target,
                stage_path,
                expected_sha,
                ver_arg,
                gen_arg,
                fence_root_arg,
                extra_stage_arg,
                ws_root_arg,
            ],
        )
        _raise_for_publish_outcome(
            exit_code,
            output,
            action="publish",
            rel_path=rel_path,
            expected_version=expected_version,
            writer_gen=writer_gen,
        )
        return

    fence_root_arg = "" if _is_remote_sandbox_runtime(backend) else _digest_fence_root()
    extra_stage_arg = target_stage_override if _is_remote_sandbox_runtime(backend) else (target_stage_override or stage_dir_abs or "")

    inline_b64 = base64.b64encode(zlib.compress(md_bytes, level=6)).decode("ascii")
    if len(inline_b64) <= _INLINE_DIGEST_B64_LIMIT:
        cmd = " ".join(
            [
                "python3",
                "-c",
                shlex.quote(_SANDBOX_PUBLISH_INLINE_SCRIPT),
                shlex.quote(target_path),
                shlex.quote(inline_b64),
                shlex.quote(expected_sha),
                shlex.quote(ver_arg),
                shlex.quote(gen_arg),
                shlex.quote(fence_root_arg),
                shlex.quote(extra_stage_arg),
                shlex.quote(ws_root_arg),
            ]
        )
        exit_code, output = await _exec_digest_sandbox_cmd(backend, cmd)
        _raise_for_publish_outcome(
            exit_code,
            output,
            action="publish",
            rel_path=rel_path,
            expected_version=expected_version,
            writer_gen=writer_gen,
        )
        return

    # Large-payload publish: mask payload with an ephemeral key kept strictly in backend memory
    # and write chunks ONLY to the target-side private fence directory (outside workspace).
    # Final version check, unmasking, SHA-256 verification, out-of-workspace staging, atomic
    # os.replace, and post-replace verification all execute inside ONE target-side flock.
    enc_key = os.urandom(32)
    cipher_bytes = _xor_stream(md_bytes, enc_key)
    stage_name = f".stage.{int(expected_version)}.{int(writer_gen)}.{uuid4().hex[:8]}.bin"
    chunks = [
        cipher_bytes[i : i + _PUBLISH_CHUNK_RAW_LIMIT]
        for i in range(0, len(cipher_bytes), _PUBLISH_CHUNK_RAW_LIMIT)
    ] or [b""]
    for idx, raw_chunk in enumerate(chunks):
        mode_flag = "first" if idx == 0 else "append"
        b64_cchunk = base64.b64encode(raw_chunk).decode("ascii")
        chunk_cmd = " ".join(
            [
                "python3",
                "-c",
                shlex.quote(_SANDBOX_PUBLISH_CHUNK_SCRIPT),
                shlex.quote(target_path),
                shlex.quote(stage_name),
                shlex.quote(mode_flag),
                shlex.quote(b64_cchunk),
                shlex.quote(ver_arg),
                shlex.quote(gen_arg),
                shlex.quote(fence_root_arg),
            ]
        )
        exit_code, output = await _exec_digest_sandbox_cmd(backend, chunk_cmd)
        _raise_for_publish_outcome(
            exit_code,
            output,
            action=f"publish chunk {idx}",
            rel_path=rel_path,
            expected_version=expected_version,
            writer_gen=writer_gen,
        )

    b64_key = base64.b64encode(enc_key).decode("ascii")
    commit_cmd = " ".join(
        [
            "python3",
            "-c",
            shlex.quote(_SANDBOX_PUBLISH_COMMIT_SCRIPT),
            shlex.quote(target_path),
            shlex.quote(stage_name),
            shlex.quote(expected_sha),
            shlex.quote(b64_key),
            shlex.quote(ver_arg),
            shlex.quote(gen_arg),
            shlex.quote(fence_root_arg),
            shlex.quote(extra_stage_arg),
            shlex.quote(ws_root_arg),
        ]
    )
    exit_code, output = await _exec_digest_sandbox_cmd(backend, commit_cmd)
    _raise_for_publish_outcome(
        exit_code,
        output,
        action="publish commit",
        rel_path=rel_path,
        expected_version=expected_version,
        writer_gen=writer_gen,
    )


async def _publish_remove_to_sandbox(
    backend: Any,
    *,
    target_path: str,
    rel_path: str,
    expected_version: int = 0,
    writer_gen: int = 0,
) -> None:
    host_bind_target = _resolve_host_bind_mount_target(backend, target_path)
    if host_bind_target is not None:
        fence_root_arg = _digest_fence_root()
        exit_code, output = await _exec_isolated_host_publisher(
            _SANDBOX_REMOVE_SCRIPT,
            [
                host_bind_target,
                str(int(expected_version)),
                str(int(writer_gen)),
                fence_root_arg,
            ],
        )
        _raise_for_publish_outcome(
            exit_code,
            output,
            action="remove",
            rel_path=rel_path,
            expected_version=expected_version,
            writer_gen=writer_gen,
        )
        return

    fence_root_arg = "" if _is_remote_sandbox_runtime(backend) else _digest_fence_root()
    cmd = " ".join(
        [
            "python3",
            "-c",
            shlex.quote(_SANDBOX_REMOVE_SCRIPT),
            shlex.quote(target_path),
            shlex.quote(str(int(expected_version))),
            shlex.quote(str(int(writer_gen))),
            shlex.quote(fence_root_arg),
        ]
    )
    exit_code, output = await _exec_digest_sandbox_cmd(backend, cmd)
    _raise_for_publish_outcome(
        exit_code,
        output,
        action="remove",
        rel_path=rel_path,
        expected_version=expected_version,
        writer_gen=writer_gen,
    )


async def _atomic_fenced_publish_on_backend(
    backend: Any,
    *,
    action: str,
    target_path: str,
    stage_dir: str,
    md_bytes: bytes | None,
    expected_version: int,
    writer_gen: int,
    date_et: str,
    rel_path: str,
) -> None:
    """Publish or remove a conversation digest using ONE lock and ONE version state.

    - Local / Docker bind-mount backends share the SINGLE canonical lock & version state
      under ``_digest_fence_root()`` (``lock``, ``ver.json``, ``intent.json``) across both
      pre-check and isolated target publish/remove (zero secondary ``.digest-lock`` or
      ``.digest-gen`` files).
    - Remote sandbox runtimes enforce the SINGLE canonical lock & version state inside the
      target sandbox's private fence directory (no duplicate backend version file).
    """
    my_ver = int(expected_version)
    my_gen = int(writer_gen)
    is_remote = _is_remote_sandbox_runtime(backend)
    host_bind_target = _resolve_host_bind_mount_target(backend, target_path)
    local_raw_target = host_bind_target if host_bind_target is not None else (None if is_remote else target_path)

    if local_raw_target is not None:
        _locked_target, _fdir, cur_ver, cur_gen, is_stale, pending_remove = await asyncio.to_thread(
            _precheck_and_mark_local_fence,
            local_raw_target,
            my_ver=my_ver,
            my_gen=my_gen,
            action=action,
        )
        if is_stale:
            if pending_remove:
                try:
                    await _publish_remove_to_sandbox(
                        backend,
                        target_path=target_path,
                        rel_path=rel_path,
                        expected_version=cur_ver,
                        writer_gen=cur_gen,
                    )
                except Exception:
                    pass
            raise StaleDigestWriteError(
                f"Aborted stale digest sandbox {action} for date_et={date_et} path={rel_path} "
                f"(version={my_ver}, writer_gen={my_gen})",
                file_dirty=False,
            )

    if action == "write":
        if md_bytes is None:
            raise ValueError("missing digest write payload")
        stage_path: str | None = None
        stage_dir_abs: str | None = None
        if host_bind_target is not None:
            stage_dir_abs = _ensure_backend_stage_dir(stage_dir)
            stage_path = _stage_digest_in_backend_storage(
                stage_dir_abs,
                expected_version=my_ver,
                writer_gen=my_gen,
                md_bytes=md_bytes,
            )
        try:
            staged_final = Path(stage_path).read_bytes() if stage_path is not None else md_bytes
            await _publish_final_bytes_to_sandbox(
                backend,
                target_path=target_path,
                md_bytes=staged_final,
                expected_version=my_ver,
                writer_gen=my_gen,
                rel_path=rel_path,
                stage_path=stage_path,
                stage_dir_abs=stage_dir_abs,
            )
        finally:
            if stage_path is not None:
                _unlink_quiet_local(stage_path)
            if stage_dir_abs is not None:
                _reap_backend_stage_files(stage_dir_abs, my_ver, my_gen, include_equal=True)
    elif action == "remove":
        await _publish_remove_to_sandbox(
            backend,
            target_path=target_path,
            rel_path=rel_path,
            expected_version=my_ver,
            writer_gen=my_gen,
        )
    else:
        raise ValueError(f"unknown action: {action}")


def archive_owner_user_id() -> str:
    """Return the owner user ID for conversation archive billing and workspace rendering.

    Resolves the primary administrator from PostgreSQL when multi-user auth is enabled;
    falls back to ``LOCAL_DEV_USER_ID`` when unconfigured or in single-user OSS mode.
    """
    from src.dalton.access_tiers import get_primary_admin_user_id_sync

    primary = get_primary_admin_user_id_sync()
    return primary if primary else LOCAL_DEV_USER_ID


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
        "LANGALPHA_CONFIG_FILE",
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
    from harness.agent.backends.sandbox import SandboxBackend
    from harness.core.paths import SandboxLayout
    from src.server.database.workspace import get_workspace
    from src.server.services.workspace_manager import WorkspaceManager

    try:
        workspace_manager = WorkspaceManager.get_instance()
    except ValueError:
        from harness.config import ConfigContext, load_from_files
        from scripts.dalton import bridge_subprocess_env
        from src.dalton.llm.complete import ensure_agent_runtime

        ensure_agent_runtime()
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
        stage_dir = _digest_stage_dir(
            target_path, backend=eff_backend, workspace_id=str(workspace_id) if workspace_id else None
        )
        await _atomic_fenced_publish_on_backend(
            eff_backend,
            action="write",
            target_path=target_path,
            stage_dir=stage_dir,
            md_bytes=md_text.encode("utf-8"),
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
            stage_dir = _digest_stage_dir(
                target_path,
                backend=eff_backend,
                workspace_id=str(workspace_id) if workspace_id else None,
            )
            await _atomic_fenced_publish_on_backend(
                eff_backend,
                action="remove",
                target_path=target_path,
                stage_dir=stage_dir,
                md_bytes=None,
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
    from src.server.database.home_workspace import (
        get_home_workspace_id,
        is_home_id,
        is_home_stand_in_row,
        is_unbound,
    )

    ticker_map: dict[str, str] = {}
    home_ws_id: str | None = None
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            if user_id is not None:
                await cur.execute(
                    """
                    SELECT workspace_id, user_id, name, status, config
                    FROM workspaces
                    WHERE status <> 'deleted' AND user_id = %s
                    """,
                    (user_id,),
                )
            else:
                await cur.execute(
                    """
                    SELECT workspace_id, user_id, name, status, config
                    FROM workspaces
                    WHERE status <> 'deleted'
                    """
                )
            rows = await cur.fetchall()
            for r in rows or []:
                ws_id = str(r["workspace_id"])
                name = str(r.get("name") or "").strip()
                if is_home_stand_in_row(r):
                    continue
                if is_home_id(r.get("user_id"), ws_id):
                    home_ws_id = ws_id
                elif is_unbound(r):
                    # A former Home left by an account merge is no ticker's workspace.
                    continue
                elif name:
                    ticker_map[name.upper()] = ws_id

    if home_ws_id is None and user_id:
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
