"""Shared doubles for the dalton unit suite.

The publish audit routes its CPU phases through the killable subprocess runner
(``src.dalton/heavy_compute``). In unit tests that runner is replaced with an
off-loop executor: the phases' own logic (deadline checks included) still runs,
while the suite stays fast and hermetic. The runner itself has its own direct
tests in ``test_heavy_compute.py`` and one whole-audit test in
``test_audit_real_subprocess.py``, which DO NOT go through this fixture —
mark a test with ``@pytest.mark.real_heavy_subprocess`` to keep the real runner.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.heavy_compute import run_in_heavy_subprocess


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--update-everflow-snapshots",
        action="store_true",
        default=False,
        help="Regenerate Everflow profile parity snapshot baselines under tests/unit/dalton/snapshots/everflow/.",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "real_heavy_subprocess: keep the real killable-subprocess runner (no inline double)",
    )
    config.addinivalue_line(
        "markers",
        "real_external_access_db: keep the real Postgres external-access override loader & host DB pool",
    )
    config.addinivalue_line(
        "markers",
        "real_member_removal_ledger: keep the real dalton_member_removals DB query (no empty-ledger autouse stub)",
    )
    config.addinivalue_line(
        "markers",
        "real_member_transfer: keep the real transferring-row claim in the member removal worker",
    )


async def _run_off_loop(
    fn: Any,
    /,
    *args: Any,
    timeout_s: float | None = None,
    deadline: float | None = None,
    label: str = "",
    **kwargs: Any,
) -> Any:
    # In a thread, like the real runner's wait pool: the audit's hotspots must
    # stay off the event loop even under the double
    # (test_audit_config_and_offload asserts exactly that).
    return await asyncio.to_thread(fn, *args, **kwargs)


@pytest.fixture(autouse=True)
def inline_heavy_compute(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    if request.node.get_closest_marker("real_heavy_subprocess"):
        # The real runner: spawn, pickle, and child imports are exactly what
        # the marked test means to exercise.
        yield
        return
    runner = create_autospec(run_in_heavy_subprocess, side_effect=_run_off_loop)
    from src.dalton.publish import audit as audit_mod
    from src.dalton.publish import service as service_mod

    monkeypatch.setattr(audit_mod, "run_in_heavy_subprocess", runner)
    monkeypatch.setattr(service_mod, "run_in_heavy_subprocess", runner)
    yield


@pytest.fixture(autouse=True)
def _isolated_bridge_env_file(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
):
    """Point the bridge at an empty env file, never the machine's real one.

    The bridge loads ``DALTON_BRIDGE_ENV_FILE`` (default
    ``~/.config/dalton/researchdata-bridge.env``) into ``os.environ`` when it
    builds its config. Read in a unit test, real tokens and Seed-ASR / TOS keys
    would land in the test process and switch the ASR worker from the fake to
    the real one. A test that needs file-backed settings writes its own file.

    ``BridgeConfig()`` also writes the tokens from that file into ``os.environ``
    (only when unset) and pops ``GEMINI_API_KEY``. Each test starts with the
    tokens unset and gets these keys back as they were, so a token one test
    loaded can't shadow the next test's file (401 instead of 503).

    The changes are recorded twice, and either record alone would lose values:
    - in the test's ``monkeypatch``, whose final undo runs after the test's own
      ``monkeypatch.setenv`` restores and so writes the originals last;
    - in a MonkeyPatch of its own, restored after module fixtures clean up,
      because a module fixture may undo ``monkeypatch`` early and then prune
      ``os.environ`` to its snapshot (``test_deployment_credentials_api``).
    Both restore before class- or module-scoped fixtures tear down.
    """
    empty = tmp_path_factory.getbasetemp() / "isolated-bridge.env"
    empty.touch(exist_ok=True)
    keys = ("DALTON_BRIDGE_ENV_FILE", "DALTON_BRIDGE_TOKEN", "DALTON_BRIDGE_ADMIN_TOKEN", "GEMINI_API_KEY")
    original = {key: os.environ.get(key) for key in keys}  # None: absent
    with pytest.MonkeyPatch.context() as own:
        for mp in (monkeypatch, own):
            # Each MonkeyPatch must record the original values, not the other's.
            for key, value in original.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            # setenv first records the value (or its absence) for undo; a bare
            # delenv on an unset key records nothing.
            for key in keys:
                mp.setenv(key, os.environ.get(key, ""))
                if original[key] is None:
                    mp.delenv(key)
            mp.setenv("DALTON_BRIDGE_ENV_FILE", str(empty))
            mp.delenv("DALTON_BRIDGE_TOKEN", raising=False)
            mp.delenv("DALTON_BRIDGE_ADMIN_TOKEN", raising=False)
        yield


@pytest.fixture(autouse=True)
def _isolated_alphaengine_ledger_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep AlphaEngine usage ledger and search cache inside per-test `tmp_path`."""
    monkeypatch.setenv(
        "DALTON_ALPHAENGINE_USAGE_FILE",
        str(tmp_path / "alphaengine_usage.jsonl"),
    )
    monkeypatch.setenv(
        "DALTON_ALPHAENGINE_CACHE_DB",
        str(tmp_path / "alphaengine_search_cache.sqlite3"),
    )
    monkeypatch.setenv(
        "DALTON_BRIDGE_CACHE_DIR",
        str(tmp_path / "bridge_cache"),
    )


@pytest.fixture(autouse=True)
def _no_claimed_signals_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Preflight now looks up the execution's own claimed signals first (restart
    recovery). Unit tests that drive preflight without a database get "none
    claimed" unless they patch ``list_signals_claimed_by`` themselves; tests of
    the real SQL call the saved function object directly."""
    from src.dalton.database import watch as watch_db

    monkeypatch.setattr(
        watch_db,
        "list_signals_claimed_by",
        create_autospec(watch_db.list_signals_claimed_by, return_value=[]),
    )


@pytest.fixture(autouse=True)
def _isolated_deployment_credential_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep setup_settings startup env snapshot and active credential snapshot hermetic per test.

    Tests that exercise endpoints or helpers calling ``setup_env._snapshot()`` /
    ``take_snapshot()`` would otherwise leave ``setup_env._at_start`` non-None for
    subsequent pre-boot tests in the same pytest worker.
    """
    from src.dalton.deployment_credentials import snapshot as dc_snapshot
    from src.server.services.setup_settings import environment as setup_env

    monkeypatch.setattr(setup_env, "_at_start", None)
    dc_snapshot.reset_active_snapshot_for_test()
    yield
    dc_snapshot.reset_active_snapshot_for_test()


@pytest.fixture(autouse=True)
def _no_external_access_db_overrides_by_default(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stub Postgres external-access override loads to ``{}`` for hermetic unit tests.

    In production ``dalton-research-host`` and ``researchdata_bridge`` read saved
    overrides from Postgres (failing closed on cold start if Postgres is unreachable).
    Unit tests block TCP sockets via ``pytest-socket``, so tests that exercise
    unrelated routes receive a clean empty override map unless marked with
    ``@pytest.mark.real_external_access_db``.
    """
    if request.node.get_closest_marker("real_external_access_db"):
        return
    from src.dalton import research_source_access as rsa
    from src.dalton.research_host import app as rh_app

    monkeypatch.setattr(
        rsa,
        "_load_overrides_from_db",
        create_autospec(rsa._load_overrides_from_db, return_value={}),
    )
    monkeypatch.setattr(
        rh_app.ResearchHostRuntime,
        "open_db_pool",
        create_autospec(rh_app.ResearchHostRuntime.open_db_pool, return_value=None),
    )


@pytest.fixture(autouse=True)
def _empty_member_removal_ledger_by_default(
    request: pytest.FixtureRequest,
) -> Any:
    """Stub ``dalton_member_removals`` active-phase lookups to ``None`` for pool-less unit tests.

    Production auth gates fail closed (HTTP 503) when the ledger cannot be queried.
    Unit tests outside ``@pytest.mark.real_member_removal_ledger`` assume an empty
    removal ledger so unrelated auth tests stay hermetic without a Postgres pool.

    Uses an isolated ``pytest.MonkeyPatch.context()`` rather than the shared
    function-scoped ``monkeypatch`` fixture so tests calling ``monkeypatch.undo()``
    never inadvertently strip the empty-ledger stub.
    """
    from src.dalton.services import member_removal_state as removal_state

    removal_state.reset_member_removal_cache_for_test()
    with pytest.MonkeyPatch.context() as mp:
        if not request.node.get_closest_marker("real_member_removal_ledger"):
            from src.dalton.database import member_removals as member_removals_db

            mp.setattr(
                member_removals_db,
                "get_active_removal_phase",
                create_autospec(
                    member_removals_db.get_active_removal_phase,
                    return_value=None,
                ),
            )
            mp.setattr(
                member_removals_db,
                "get_active_removal_phase_by_email",
                create_autospec(
                    member_removals_db.get_active_removal_phase_by_email,
                    return_value=None,
                ),
            )
            mp.setattr(
                member_removals_db,
                "list_active_removal_identities",
                create_autospec(
                    member_removals_db.list_active_removal_identities,
                    return_value=(set(), set()),
                ),
            )
            mp.setattr(
                member_removals_db,
                "list_active_member_removals",
                create_autospec(
                    member_removals_db.list_active_member_removals,
                    return_value=[],
                ),
            )
            from contextlib import asynccontextmanager as _acm

            @_acm
            async def _noop_sync_tx(*, user_id: str, email: str | None = None):
                yield None

            mp.setattr(
                removal_state,
                "serialized_auth_sync_tx",
                create_autospec(
                    removal_state.serialized_auth_sync_tx,
                    side_effect=_noop_sync_tx,
                ),
            )
        yield
    removal_state.reset_member_removal_cache_for_test()


@pytest.fixture(autouse=True)
def _no_member_transfer_claim_by_default(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker tries the transferring-row claim after its other claims come up empty;
    the worker suites' in-memory databases model only those, so it answers "none" here."""
    if request.node.get_closest_marker("real_member_transfer"):
        return
    from src.dalton.services import member_transfer

    monkeypatch.setattr(
        member_transfer,
        "claim_next_member_transfer",
        create_autospec(member_transfer.claim_next_member_transfer, return_value=None),
    )


@pytest.fixture(autouse=True)
def _reset_tier_and_credential_caches() -> Any:
    """Keep access-tier 5s fenced cache and primary-admin/holder LKG hermetic per test."""
    from src.dalton import access_tiers as access_tiers_mod
    from src.dalton import credentials as credentials_mod
    from src.dalton import invites as invites_mod

    access_tiers_mod.reset_access_tier_caches_for_test()
    credentials_mod.reset_credential_caches_for_test()
    invites_mod.invalidate_team_members_cache()
    yield
    access_tiers_mod.reset_access_tier_caches_for_test()
    credentials_mod.reset_credential_caches_for_test()
    invites_mod.invalidate_team_members_cache()


def _capture_roster_originals() -> dict[str, Any]:
    from src.dalton import access_tiers as at_mod
    from src.dalton import credentials as cred_mod
    from src.dalton.auth import roles as roles_mod
    from src.dalton.database import members as members_db

    return {
        "get_user_role": roles_mod.get_user_role,
        "get_owner_tier_row": roles_mod.get_owner_tier_row,
        "get_owner_tier_rows_batch": roles_mod.get_owner_tier_rows_batch,
        "list_admin_user_ids": roles_mod.list_admin_user_ids,
        "get_credential_holder_id": roles_mod.get_credential_holder_id,
        "get_roster_import_state": roles_mod.get_roster_import_state,
        "_fetch_local_role_sync": at_mod._fetch_local_role_sync,
        "_fetch_owner_tier_sync_row": at_mod._fetch_owner_tier_sync_row,
        "_list_local_admin_ids_sync": at_mod._list_local_admin_ids_sync,
        "_fetch_local_primary_admin_sync": at_mod._fetch_local_primary_admin_sync,
        "_fetch_local_holder_id_sync": cred_mod._fetch_local_holder_id_sync,
        "_fetch_local_is_admin_sync": cred_mod._fetch_local_is_admin_sync,
        "list_local_role_member_emails": members_db.list_local_role_member_emails,
        "list_roster_pending_emails": members_db.list_roster_pending_emails,
        "has_pending_role_by_uuid": members_db.has_pending_role_by_uuid,
        "get_member_by_email": members_db.get_member_by_email,
        "list_member_emails": members_db.list_member_emails,
    }


_ROSTER_ORIGINALS: dict[str, Any] = _capture_roster_originals()


def wire_db_roster_doubles(
    monkeypatch: pytest.MonkeyPatch,
    *,
    users_by_id: dict[str, dict[str, Any]] | None = None,
    roles_by_id: dict[str, str] | None = None,
    holder_user_id: str | None = None,
    member_emails: set[str] | None = None,
    pending_emails: set[str] | None = None,
    pending_role_user_ids: set[str] | None = None,
    holder_sealed: bool = True,
    patch_members_db: bool = True,
) -> None:
    """Install ``create_autospec`` DB doubles for Step 2 unified DB tier/credential lookups."""
    from src.dalton import access_tiers as at_mod
    from src.dalton import credentials as cred_mod
    from src.dalton.auth import roles as roles_mod
    from src.dalton.database import members as members_db

    users = dict(users_by_id or {})
    roles = {str(k).strip(): str(v).strip().lower() for k, v in (roles_by_id or {}).items()}
    members = {str(e).strip().lower() for e in (member_emails or set()) if str(e).strip()}
    pending = {str(e).strip().lower() for e in (pending_emails or set()) if str(e).strip()}
    pending_uuids = {str(u).strip() for u in (pending_role_user_ids or set()) if str(u).strip()}
    admins = [uid for uid, t in roles.items() if t == "admin"]
    if holder_user_id and holder_user_id in admins and admins[0] != holder_user_id:
        admins = [holder_user_id, *[u for u in admins if u != holder_user_id]]

    async def _get_user_role(uid: str, *, conn: Any = None) -> Any:
        return roles.get(str(uid or "").strip())

    async def _get_owner_tier_row(uid: str, *, conn: Any = None) -> tuple[Any, str, bool]:
        c = str(uid or "").strip()
        urow = users.get(c)
        if urow is None:
            if c in roles:
                return roles[c], "", True
            return None, "", False
        email = str(urow.get("email") or "").strip().lower()
        return roles.get(c), email, True

    async def _get_owner_tier_rows_batch(uids: Any, *, conn: Any = None) -> dict[str, tuple[Any, str]]:
        out: dict[str, tuple[Any, str]] = {}
        for raw in uids:
            c = str(raw or "").strip()
            if not c:
                continue
            urow = users.get(c)
            if urow is not None:
                out[c] = (roles.get(c), str(urow.get("email") or "").strip().lower())
            elif c in roles:
                out[c] = (roles[c], "")
        return out

    async def _list_admins(*, conn: Any = None) -> list[str]:
        return list(admins)

    async def _get_holder(*, conn: Any = None) -> str | None:
        return holder_user_id

    async def _get_import_state(*, conn: Any = None) -> dict[str, Any]:
        return {"singleton_id": 1, "roles_sealed": True, "holder_sealed": holder_sealed, "imported_at": None}

    def _fetch_role_sync(uid: str) -> Any:
        return roles.get(str(uid or "").strip())

    def _fetch_owner_sync(uid: str) -> tuple[Any, str, bool]:
        c = str(uid or "").strip()
        urow = users.get(c)
        if urow is None:
            if c in roles:
                return roles[c], "", True
            return None, "", False
        return roles.get(c), str(urow.get("email") or "").strip().lower(), True

    def _fetch_holder_sync() -> str | None:
        return holder_user_id

    def _fetch_is_admin_sync(uid: str) -> bool:
        return roles.get(str(uid or "").strip()) == "admin"

    def _fetch_primary_admin_sync() -> str | None:
        if holder_user_id and roles.get(holder_user_id) == "admin":
            return holder_user_id
        return admins[0] if admins else holder_user_id

    monkeypatch.setattr(roles_mod, "get_user_role", create_autospec(_ROSTER_ORIGINALS["get_user_role"], side_effect=_get_user_role))
    monkeypatch.setattr(roles_mod, "get_owner_tier_row", create_autospec(_ROSTER_ORIGINALS["get_owner_tier_row"], side_effect=_get_owner_tier_row))
    monkeypatch.setattr(roles_mod, "get_owner_tier_rows_batch", create_autospec(_ROSTER_ORIGINALS["get_owner_tier_rows_batch"], side_effect=_get_owner_tier_rows_batch))
    monkeypatch.setattr(roles_mod, "list_admin_user_ids", create_autospec(_ROSTER_ORIGINALS["list_admin_user_ids"], side_effect=_list_admins))
    monkeypatch.setattr(roles_mod, "get_credential_holder_id", create_autospec(_ROSTER_ORIGINALS["get_credential_holder_id"], side_effect=_get_holder))
    monkeypatch.setattr(roles_mod, "get_roster_import_state", create_autospec(_ROSTER_ORIGINALS["get_roster_import_state"], side_effect=_get_import_state))
    monkeypatch.setattr(at_mod, "_fetch_local_role_sync", create_autospec(_ROSTER_ORIGINALS["_fetch_local_role_sync"], side_effect=_fetch_role_sync))
    monkeypatch.setattr(at_mod, "_fetch_owner_tier_sync_row", create_autospec(_ROSTER_ORIGINALS["_fetch_owner_tier_sync_row"], side_effect=_fetch_owner_sync))
    monkeypatch.setattr(at_mod, "_list_local_admin_ids_sync", create_autospec(_ROSTER_ORIGINALS["_list_local_admin_ids_sync"], return_value=list(admins)))
    monkeypatch.setattr(at_mod, "_fetch_local_primary_admin_sync", create_autospec(_ROSTER_ORIGINALS["_fetch_local_primary_admin_sync"], side_effect=_fetch_primary_admin_sync))
    monkeypatch.setattr(cred_mod, "_fetch_local_holder_id_sync", create_autospec(_ROSTER_ORIGINALS["_fetch_local_holder_id_sync"], side_effect=_fetch_holder_sync))
    monkeypatch.setattr(cred_mod, "_fetch_local_is_admin_sync", create_autospec(_ROSTER_ORIGINALS["_fetch_local_is_admin_sync"], side_effect=_fetch_is_admin_sync))

    if patch_members_db:
        role_emails = {
            str(users[uid].get("email") or "").strip().lower()
            for uid in roles
            if uid in users and str(users[uid].get("email") or "").strip()
        }

        async def _list_role_emails(*, conn: Any = None) -> set[str]:
            return set(role_emails)

        async def _list_pending_emails(*, conn: Any = None) -> set[str]:
            return set(pending)

        async def _has_pending_uuid(user_id: str, *, conn: Any = None) -> bool:
            return str(user_id or "").strip() in pending_uuids

        async def _get_member(email: str, *, conn: Any = None) -> dict[str, Any] | None:
            norm = str(email or "").strip().lower()
            if norm in members:
                return {"email": norm, "username": norm.split("@", 1)[0], "source": "invite", "invited_by_user_id": holder_user_id}
            return None

        async def _list_member_emails(*, conn: Any = None) -> set[str]:
            return set(members)

        monkeypatch.setattr(members_db, "list_local_role_member_emails", create_autospec(_ROSTER_ORIGINALS["list_local_role_member_emails"], side_effect=_list_role_emails))
        monkeypatch.setattr(members_db, "list_roster_pending_emails", create_autospec(_ROSTER_ORIGINALS["list_roster_pending_emails"], side_effect=_list_pending_emails))
        monkeypatch.setattr(members_db, "has_pending_role_by_uuid", create_autospec(_ROSTER_ORIGINALS["has_pending_role_by_uuid"], side_effect=_has_pending_uuid))
        monkeypatch.setattr(members_db, "get_member_by_email", create_autospec(_ROSTER_ORIGINALS["get_member_by_email"], side_effect=_get_member))
        monkeypatch.setattr(members_db, "list_member_emails", create_autospec(_ROSTER_ORIGINALS["list_member_emails"], side_effect=_list_member_emails))

    at_mod.reset_access_tier_caches_for_test()
    cred_mod.reset_credential_caches_for_test()


@pytest.fixture
def yaml_mandate_without_db(monkeypatch: pytest.MonkeyPatch) -> None:
    """Thesis saves read the team odds hurdles from the database; use the dalton.yaml values instead."""
    from src.dalton import mandate as mandate_mod
    from src.dalton.settings import get_dalton_mandate_settings

    monkeypatch.setattr(
        mandate_mod,
        "get_effective_mandate",
        create_autospec(
            mandate_mod.get_effective_mandate, return_value=get_dalton_mandate_settings()
        ),
    )
