"""Vendor keys and the sandbox choice a self-hosted deployment sets in the app."""


# DALTON-HOOK(deployment-credentials): keep /api/v1/setup/* closed under Dalton while enabling
# saved deployment settings loading and preserving Dalton's autodetect=False sandbox policy.
def loads_saved_settings() -> bool:
    from src.config.settings import HOST_MODE

    return HOST_MODE == "oss"


def autodetect_sandbox() -> bool:
    from src.dalton.settings import is_dalton_enabled

    return not is_dalton_enabled()
