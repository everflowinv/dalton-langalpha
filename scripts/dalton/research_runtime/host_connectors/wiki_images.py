"""Everflow post-ingest hook that enqueues wiki PDF/DOCX originals into the image queue."""

from __future__ import annotations

from collections.abc import Callable
import logging
from pathlib import Path
import sys
import threading
import time
from typing import Any

from .market_digest_internal import (
    _bridge_subprocess_env,
    _market_digest_embed_base_env,
    read_host_env_file_key,
)

logger = logging.getLogger("dalton-research-host")

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
_ENQUEUE_SUFFIXES: frozenset[str] = frozenset({".pdf", ".docx"})
_PENDING_RETRY_DELAY_S: float = 60.0
_PENDING_MAX_RETRIES: int = 3
_PARTIAL_MAX_ROUNDS: int = 10


def _load_research_images() -> Any:
    scripts_dir = str(_SCRIPTS_DIR)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_images

    return research_images


def build_wiki_image_drain_env(
    *,
    data_root: Path,
    code_root: Path | None = None,
    host_env_file: Path | None = None,
) -> dict[str, str]:
    """Build scrubbed subprocess env for `research_images.drain`, adding `GEMINI_API_KEY` from the host env file."""
    base = _market_digest_embed_base_env()
    base["DALTON_RESEARCH_HOME"] = str(data_root)
    if code_root is not None:
        base["DALTON_RESEARCH_CODE"] = str(code_root)
    key = read_host_env_file_key(host_env_file, "GEMINI_API_KEY")
    extra_env = {"GEMINI_API_KEY": key} if key else None
    allow_keys = ("GEMINI_API_KEY",) if key else ()
    return _bridge_subprocess_env().build_nonarchive_subprocess_env(
        base,
        extra_env=extra_env,
        allow_keys=allow_keys,
    )


def _log_drain_failure(result: Any) -> None:
    """Log a warning for failed drain calls using only safe, non-sensitive summary fields."""
    if isinstance(result, dict):
        status = result.get("status")
        error = result.get("error")
        indexed = result.get("indexed")
        skipped = result.get("skipped")
        errors = result.get("errors")
    else:
        status = None
        error = "invalid_drain_result"
        indexed = None
        skipped = None
        errors = None
    logger.warning(
        "company-wiki image drain returned ok=False: status=%r error=%r indexed=%r skipped=%r errors=%r",
        status,
        error,
        indexed,
        skipped,
        errors,
    )


def _drain_with_pending_retry(
    ri: Any,
    drain_env: dict[str, str],
    *,
    retry_delay_s: float,
    max_retries: int,
    sleep_fn: Callable[[float], None] | None = None,
) -> Any:
    result = ri.drain("company-wiki", env=drain_env)
    retries = 0
    while (
        isinstance(result, dict)
        and result.get("status") == "pending"
        and retries < max_retries
    ):
        (sleep_fn or time.sleep)(retry_delay_s)
        retries += 1
        result = ri.drain("company-wiki", env=drain_env)
    return result


def make_wiki_image_post_ingest_hook(
    *,
    data_root: Path | str,
    code_root: Path | str | None = None,
    host_env_file: Path | str | None = None,
    pending_retry_delay_s: float = _PENDING_RETRY_DELAY_S,
    max_pending_retries: int = _PENDING_MAX_RETRIES,
    sleep_fn: Callable[[float], None] | None = None,
) -> Callable[[dict[str, Any]], None]:
    """Create a post-ingest callback that enqueues PDF/DOCX originals and drains in the background."""
    resolved_data_root = Path(data_root).expanduser().resolve()
    resolved_code_root = Path(code_root).expanduser().resolve() if code_root else None
    env_file_path = Path(host_env_file).expanduser() if host_env_file else None
    state_lock = threading.Lock()
    drain_running = False
    drain_pending = False

    def _on_wiki_post_ingest(info: dict[str, Any]) -> None:
        nonlocal drain_running, drain_pending

        suffix = str(info.get("original_suffix") or "").strip().lower()
        if suffix not in _ENQUEUE_SUFFIXES:
            return
        doc_id = str(info.get("doc_id") or "").strip()
        original_path = str(info.get("original_path") or "").strip()
        if not doc_id or not original_path:
            return

        target_type = str(info.get("target_type") or "").strip().lower()
        target = info.get("target")
        raw_tags = info.get("tags")
        tags = list(raw_tags) if isinstance(raw_tags, (list, tuple)) else []
        metadata = {
            "title": str(info.get("title") or ""),
            "date": str(info.get("date") or ""),
            "parent_document_id": doc_id,
            "original_source": str(info.get("source") or "company-wiki"),
            "company": target if target_type == "company" else None,
            "sector": target if target_type == "sector" else None,
            "tags": tags,
        }

        ri = _load_research_images()
        ri.enqueue(
            "company-wiki",
            doc_id,
            "file",
            {"path": original_path},
            metadata,
            root=resolved_data_root,
        )

        with state_lock:
            if drain_running:
                drain_pending = True
                return
            drain_running = True
            drain_pending = False

        def _run_drain() -> None:
            nonlocal drain_running, drain_pending
            released = False
            partial_rounds = 0
            try:
                while True:
                    result: Any = None
                    try:
                        drain_env = build_wiki_image_drain_env(
                            data_root=resolved_data_root,
                            code_root=resolved_code_root,
                            host_env_file=env_file_path,
                        )
                        result = _drain_with_pending_retry(
                            ri,
                            drain_env,
                            retry_delay_s=pending_retry_delay_s,
                            max_retries=max_pending_retries,
                            sleep_fn=sleep_fn,
                        )
                        if not isinstance(result, dict) or result.get("ok") is not True:
                            _log_drain_failure(result)
                    except Exception as exc:
                        logger.warning(
                            "company-wiki image drain failed: error=%s",
                            type(exc).__name__,
                        )
                    # A long PDF is extracted 20 pages per pass (the page cursor moves even when a
                    # pass finds no images), so keep going on `partial`, bounded per batch of uploads.
                    if (
                        isinstance(result, dict)
                        and result.get("ok") is True
                        and result.get("status") == "partial"
                        and partial_rounds < _PARTIAL_MAX_ROUNDS
                    ):
                        partial_rounds += 1
                        continue
                    with state_lock:
                        if drain_pending:
                            drain_pending = False
                            partial_rounds = 0
                            continue
                        drain_running = False
                        released = True
                        return
            finally:
                if not released:
                    with state_lock:
                        drain_running = False

        try:
            thread = threading.Thread(
                target=_run_drain,
                name="company-wiki-image-drain",
                daemon=True,
            )
            thread.start()
        except Exception:
            with state_lock:
                drain_running = False
            raise

    return _on_wiki_post_ingest


__all__ = [
    "build_wiki_image_drain_env",
    "make_wiki_image_post_ingest_hook",
]
