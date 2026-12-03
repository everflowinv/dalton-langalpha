"""Minimal local-directory filesystem backend for blind ``check_draft`` evaluation.

Implements only the backend interface consumed by ``run_check_draft`` and its
workspace-file loaders (``_resolve_facts_markdown``,
``_load_referenced_model_cells``, ``_load_evidence_ref_bodies``,
``_check_unrecalculated_models``, and sidecar reads/writes), keeping every read
and write strictly confined to the exported local directory.
"""

from __future__ import annotations

import asyncio
import posixpath
from pathlib import Path


class LocalDirBackend:
    """Read/write workspace files against a local directory on disk.

    Method signatures and not-found semantics match ``SandboxBackend``
    (``src/ptc_agent/agent/backends/sandbox.py``):
    - ``workspace_dir``: absolute POSIX path to the root directory
    - ``aread_text(file_path) -> str | None``
    - ``adownload_file_bytes(file_path) -> bytes | None``
    - ``aread_bytes(file_path) -> bytes | None``
    - ``awrite_text(file_path, content) -> bool``
    """

    def __init__(self, root_dir: str | Path) -> None:
        root = Path(root_dir).expanduser().resolve()
        if root.exists() and not root.is_dir():
            raise ValueError(f"LocalDirBackend root is not a directory: {root}")
        self._root = root

    @property
    def root_path(self) -> Path:
        return self._root

    @property
    def workspace_dir(self) -> str:
        """Absolute workspace root path used by ``_normalize_workspace_path``."""
        return self._root.as_posix()

    def _resolve_path(self, file_path: str) -> Path | None:
        """Resolve ``file_path`` inside ``self._root``, returning ``None`` if outside."""
        raw = str(file_path or "").replace("\\", "/").strip()
        if not raw or "\x00" in raw:
            return None

        if raw.startswith("/"):
            candidate = Path(raw).resolve()
        else:
            norm = posixpath.normpath(raw)
            if norm in ("", ".", "..") or norm.startswith("../"):
                return None
            candidate = (self._root / norm).resolve()

        if candidate == self._root or not candidate.is_relative_to(self._root):
            return None
        return candidate

    def local_path_for(self, file_path: str) -> Path:
        """Return the resolved local ``Path`` for ``file_path`` or raise ``ValueError``."""
        resolved = self._resolve_path(file_path)
        if resolved is None:
            raise ValueError(f"Path escapes local workspace root {self._root}: {file_path!r}")
        return resolved

    def _read_bytes_sync(self, file_path: str) -> bytes | None:
        target = self._resolve_path(file_path)
        if target is None or not target.is_file():
            return None
        try:
            return target.read_bytes()
        except OSError:
            return None

    def _read_text_sync(self, file_path: str) -> str | None:
        raw = self._read_bytes_sync(file_path)
        if raw is None:
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def _write_text_sync(self, file_path: str, content: str) -> bool:
        target = self.local_path_for(file_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return True

    async def aread_text(self, file_path: str) -> str | None:
        """Read a full file as UTF-8 text. Returns ``None`` on not-found / decode failure."""
        return await asyncio.to_thread(self._read_text_sync, file_path)

    async def adownload_file_bytes(self, file_path: str) -> bytes | None:
        """Read a single file's raw bytes. Returns ``None`` on not-found."""
        return await asyncio.to_thread(self._read_bytes_sync, file_path)

    async def aread_bytes(self, file_path: str) -> bytes | None:
        """Fallback alias for reading raw bytes. Returns ``None`` on not-found."""
        return await self.adownload_file_bytes(file_path)

    async def awrite_text(self, file_path: str, content: str) -> bool:
        """Write UTF-8 text inside the local root (creating parent dirs). Returns ``True``."""
        return await asyncio.to_thread(self._write_text_sync, file_path, content)
