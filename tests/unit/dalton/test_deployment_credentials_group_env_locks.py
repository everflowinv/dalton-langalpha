"""Steps 1–4 of ``apply_dalton_effective_overrides`` read each group's source from
``resolve_credential_group_state``; these cases pin that the export matches the
per-group rules the hook carried before (one case set per group kind)."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from src.dalton.deployment_credentials import hooks
from src.dalton.deployment_credentials.catalog import (
    APNS_ENV_LOCK_KEYS,
    CREDENTIAL_GROUP_SPECS,
    FIRECRAWL_WEB_POOL_KEYS,
    SEC_IDENTITY_ENV_KEYS,
    SEC_USER_AGENT_KEY,
    is_firecrawl_pool_key,
    iter_credential_group_specs,
)
from src.dalton.sec_identity import DEFAULT_SEC_USER_AGENT, validate_sec_user_agent_header


def _legacy_steps_1_to_4(
    values: dict[str, str | None],
    rows: Mapping[str, str],
    at_start: Mapping[str, str],
) -> None:
    """The hook's own steps 1–4 before they moved onto the shared resolver."""
    fc_env_locked = any(
        is_firecrawl_pool_key(k) and isinstance(v, str) and v.strip()
        for k, v in at_start.items()
    )
    for key in FIRECRAWL_WEB_POOL_KEYS:
        if key not in values:
            continue
        if fc_env_locked:
            raw_env = at_start.get(key)
            cleaned = raw_env.strip() if isinstance(raw_env, str) else ""
            values[key] = cleaned or None
        else:
            raw_db = rows.get(key)
            cleaned_db = raw_db.strip() if isinstance(raw_db, str) else ""
            values[key] = cleaned_db or None

    if SEC_USER_AGENT_KEY in values:
        sec_env_val: str | None = None
        sec_env_locked = False
        for alias in SEC_IDENTITY_ENV_KEYS:
            raw = at_start.get(alias)
            if not isinstance(raw, str):
                continue
            cleaned, header_err = validate_sec_user_agent_header(raw)
            if header_err is not None:
                sec_env_locked = True
                sec_env_val = None
                break
            if cleaned is not None:
                sec_env_locked = True
                sec_env_val = cleaned
                break
        if sec_env_locked:
            values[SEC_USER_AGENT_KEY] = sec_env_val or DEFAULT_SEC_USER_AGENT
        elif SEC_USER_AGENT_KEY in rows:
            cleaned_saved, saved_err = validate_sec_user_agent_header(rows[SEC_USER_AGENT_KEY])
            values[SEC_USER_AGENT_KEY] = (
                cleaned_saved if (saved_err is None and cleaned_saved) else DEFAULT_SEC_USER_AGENT
            )
        else:
            values[SEC_USER_AGENT_KEY] = DEFAULT_SEC_USER_AGENT

    if any(isinstance(at_start.get(k), str) and at_start[k].strip() for k in APNS_ENV_LOCK_KEYS):
        for key in CREDENTIAL_GROUP_SPECS["apns"].keys:
            if key in values:
                raw_env = at_start.get(key)
                values[key] = raw_env if (isinstance(raw_env, str) and raw_env.strip()) else None

    for group_name, spec in iter_credential_group_specs().items():
        if group_name in ("firecrawl_keys", "sec_identity", "apns"):
            continue
        if any(isinstance(at_start.get(k), str) and at_start[k].strip() for k in spec.lock_keys):
            for key in spec.keys:
                if key in values:
                    raw_env = at_start.get(key)
                    values[key] = raw_env if (isinstance(raw_env, str) and raw_env.strip()) else None


def _upstream_values(rows: Mapping[str, str], at_start: Mapping[str, str]) -> dict[str, str | None]:
    """What upstream ``environment._value`` hands the hook: env if non-blank, else saved, else env."""
    names: set[str] = set()
    for spec in iter_credential_group_specs().values():
        names.update(spec.keys)
        names.update(spec.lock_keys)
    values: dict[str, str | None] = {}
    for name in sorted(names):
        raw_start = at_start.get(name)
        if isinstance(raw_start, str) and raw_start.strip():
            values[name] = raw_start
        else:
            values[name] = rows[name] if name in rows else raw_start
    return values


_CASES: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    # Firecrawl: whole-pool lock, also by a slot past the web pool; trimmed export.
    "firecrawl_env_primary": (
        {"FIRECRAWL_API_KEY": "  fc-env-1  ", "FIRECRAWL_API_KEY_2": "fc-env-2"},
        {"FIRECRAWL_API_KEY": "fc-saved-1", "FIRECRAWL_API_KEY_3": "fc-saved-3"},
    ),
    "firecrawl_env_backup_beyond_pool": (
        {"FIRECRAWL_API_KEY_20": "fc-env-20"},
        {"FIRECRAWL_API_KEY": "fc-saved-1", "FIRECRAWL_API_KEY_2": " fc-saved-2 "},
    ),
    "firecrawl_env_name_with_trailing_space": (
        {"FIRECRAWL_API_KEY_2 ": "fc-env-2"},
        {"FIRECRAWL_API_KEY": "fc-saved-1"},
    ),
    "firecrawl_blank_env_placeholder": (
        {"FIRECRAWL_API_KEY": "   "},
        {"FIRECRAWL_API_KEY": " fc-saved-1 ", "FIRECRAWL_API_KEY_2": ""},
    ),
    # SEC: four-alias lock, invalid env header locks to the default.
    "sec_alias_env": (
        {"EDGAR_IDENTITY": "Env Co ops@example.com"},
        {SEC_USER_AGENT_KEY: "Saved Co saved@example.com"},
    ),
    "sec_invalid_env_header": (
        {"DALTON_SEC_USER_AGENT": "bad\theader"},
        {SEC_USER_AGENT_KEY: "Saved Co saved@example.com"},
    ),
    "sec_saved_valid": ({}, {SEC_USER_AGENT_KEY: "  Saved Co saved@example.com "}),
    "sec_saved_invalid": ({}, {SEC_USER_AGENT_KEY: "bad\nheader"}),
    "sec_unset": ({}, {}),
    # APNs: five-key lock, the path alone locks the group; raw env exported.
    "apns_path_only_env": (
        {"APNS_PRIVATE_KEY_PATH": "/keys/apns.p8"},
        {"APNS_KEY_ID": "saved-kid", "APNS_TEAM_ID": "saved-team"},
    ),
    "apns_padded_env": (
        {"APNS_KEY_ID": "  KID123  ", "APNS_TEAM_ID": "TEAM"},
        {"APNS_BUNDLE_IDS": "com.example.app"},
    ),
    "apns_saved_only": ({}, {"APNS_KEY_ID": "saved-kid"}),
    # General groups: one lock key locks every member; aliases lock too.
    "general_pair_half_env": (
        {"DALTON_GOOGLE_OAUTH_CLIENT_ID": " env-id "},
        {"DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "saved-secret"},
    ),
    "general_alias_lock": (
        {"DALTON_TRANSCRIPTION_ENABLED": "true"},
        {"DALTON_CAP_TRANSCRIPTION": "false"},
    ),
    "general_blank_env_not_lock": (
        {"DALTON_GOOGLE_OAUTH_CLIENT_ID": "  "},
        {
            "DALTON_GOOGLE_OAUTH_CLIENT_ID": "saved-id",
            "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "saved-secret",
        },
    ),
}


@pytest.mark.parametrize("case", sorted(_CASES))
def test_group_env_locks_match_previous_per_group_rules(case: str) -> None:
    at_start, rows = _CASES[case]
    expected = _upstream_values(rows, at_start)
    _legacy_steps_1_to_4(expected, rows, at_start)

    actual = _upstream_values(rows, at_start)
    hooks._apply_group_env_locks(actual, rows, at_start)

    assert actual == expected
