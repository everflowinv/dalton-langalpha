"""Names of the dedicated Dalton Feishu application credentials once kept in Vault.

The credentials now live in deployment credentials (migration d068); these names
stay so sandbox-bound Vault deliveries keep stripping them and the gateway
endpoint can name them when nothing is configured.
"""

from __future__ import annotations

DEDICATED_FEISHU_VAULT_KEYS: tuple[str, str] = (
    "DALTON_FEISHU_APP_ID",
    "DALTON_FEISHU_APP_SECRET",
)
