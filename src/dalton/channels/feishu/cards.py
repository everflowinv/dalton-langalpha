"""Feishu Card JSON 2.0 size limits and image-key probe."""

from __future__ import annotations

# Keep synchronized with FEISHU_CARD_MAX_BYTES / FEISHU_CARD_MAX_ELEMENTS /
# FEISHU_CARD_TABLE_LIMIT in integrations/dalton-channel-gateway/src/channels/feishu/format.ts
FEISHU_CARD_MAX_BYTES = 30_720
FEISHU_CARD_MAX_ELEMENTS = 200
FEISHU_CARD_TABLE_LIMIT = 5
# Conservative upper bound for Feishu's uploaded image_key (img_v3_... ~44-52 chars)
_GATEWAY_IMG_KEY_PROBE = "img_v3_" + ("x" * 57)

__all__ = [
    "FEISHU_CARD_MAX_BYTES",
    "FEISHU_CARD_MAX_ELEMENTS",
    "FEISHU_CARD_TABLE_LIMIT",
    "_GATEWAY_IMG_KEY_PROBE",
]
