"""Test-only bridge for upstream image-capture and attachment-URL unit tests.

Dalton permanently operates in private-bucket mode (recording internal object
keys instead of direct bucket URLs). Upstream unit tests assert the upstream
``url`` shape via ``get_public_url``; each upstream test file uses a single
``autouse`` fixture calling one of these helpers so upstream assertions stay
verbatim while Dalton's own tests lock down the private-mode behavior.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any
from unittest.mock import create_autospec

import pytest


def bridge_captured_image_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route ``format_captured_image_ref`` through ``image_capture.get_public_url``."""
    import harness.agent.middleware.image_capture as ic
    from src.dalton import private_bucket_urls as pbu

    monkeypatch.setattr(ic, "get_public_url", lambda key: key, raising=False)
    stub = create_autospec(
        pbu.format_captured_image_ref,
        spec_set=True,
        side_effect=lambda key: ic.get_public_url(key),
    )
    monkeypatch.setattr(pbu, "format_captured_image_ref", stub)


def bridge_attachment_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Route ``attach_private_attachment_ref`` through ``multimodal_context._object_url``."""
    from src.dalton import private_bucket_urls as pbu
    from src.server.utils import multimodal_context as mm

    def _attach_public_url(
        meta: MutableMapping[str, Any],
        *,
        object_key: str,
        attachment_id: str | None = None,
    ) -> MutableMapping[str, Any]:
        cleaned = str(object_key or "").strip().lstrip("/")
        if cleaned:
            meta["url"] = mm._object_url(cleaned)
        return meta

    stub = create_autospec(
        pbu.attach_private_attachment_ref,
        spec_set=True,
        side_effect=_attach_public_url,
    )
    monkeypatch.setattr(pbu, "attach_private_attachment_ref", stub)
