#!/usr/bin/env python3
"""One-time Everflow production ops script for Watchlist Batch 4 cutover.

Preserves day-1 output parity for Richard's two company automations
(``richard-2.json`` / ``richard-coverage-weekly`` and ``richard.json`` /
``richard-earnings``):

1. Merges the historical Core / Watch roster (from ``config/dalton/coverage.yaml``
   plus the supplemental Core entry ``ANT`` formerly hardcoded in
   ``dalton-richard-coverage-weekly``) with
   ``plugins/dalton/skills/dalton-richard-earnings/references/watchlist_universe.json``
   (matching aliases such as ``3690.HK``/``MPNGY``, ``BRK-B``/``BRK.B``, and
   ``601100.SS``/``601100.SH`` without duplicating rows).
2. Imports missing tickers into ``--owner-user-id``'s personal ``dalton_coverage``
   table. For already-existing tickers:
   - ``--dry-run`` reports differences in ``sheet_section``, ``earnings.group``,
     and ``tier`` between the historical roster and current DB rows.
   - ``--apply`` aligns ``sheet_section`` and ``earnings.group`` to historical
     values (preserving day-1 report sections and earnings groups) while NEVER
     overwriting the owner's existing ``tier`` (tier diffs are printed only).
3. Binds ``metadata.watchlist_owner_user_id`` on the two explicitly specified
   company automations (``--coverage-automation-id`` and
   ``--earnings-automation-id`` are both required; no name/profile auto-guessing),
   recording ``audit_history`` in PostgreSQL, and optionally updating local
   ``richard-2.json`` / ``richard.json`` under ``--automations-dir``.

Safe by default: runs in ``--dry-run`` mode unless ``--apply`` is explicitly passed.
No user IDs or automation IDs are hardcoded anywhere in this script.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_COVERAGE_YAML = REPO_ROOT / "config" / "dalton" / "coverage.yaml"
DEFAULT_EARNINGS_UNIVERSE_JSON = (
    REPO_ROOT
    / "plugins"
    / "dalton"
    / "skills"
    / "dalton-richard-earnings"
    / "references"
    / "watchlist_universe.json"
)

OPS_ACTOR_USER_ID = "system:ops-watchlist-b4-seed-richard"
BIND_ACTION = "bind_watchlist_owner"

# Supplemental Core company formerly hardcoded in dalton-richard-coverage-weekly
# that was not yet present in config/dalton/coverage.yaml.
_SUPPLEMENTAL_WEEKLY_COMPANIES: tuple[dict[str, Any], ...] = (
    {
        "ticker": "ANT",
        "name": "Anthropic",
        "tier": "core",
        "market": "US",
        "peer_group": "ai",
        "sheet_section": "AI Native",
        "peers": [],
        "etfs": [],
        "aliases": {
            "search_names": ["Anthropic", "Claude", "ANT"],
            "adr": None,
            "earnings_tracker": "ANT",
        },
        "earnings": {"group": "A"},
        "coverage_stage": "legacy_imported",
        "note": None,
    },
)

TARGET_AUTOMATION_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "richard_coverage_weekly",
        "file_name": "richard-2.json",
        "report_profile": "richard-coverage-weekly",
        "skill_name": "dalton-richard-coverage-weekly",
    },
    {
        "key": "richard_earnings",
        "file_name": "richard.json",
        "report_profile": "richard-earnings",
        "skill_name": "dalton-richard-earnings",
    },
)


def _norm_ticker(raw: Any) -> str:
    return str(raw or "").strip().upper()


def _as_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except Exception:
            return {}
    return {}


def _canonical_ticker_keys(entry: Mapping[str, Any]) -> list[str]:
    """Return all canonical comparison keys for ``entry`` via ``normalize_ticker_key`` + aliases.

    Reuses ``src.dalton.coverage.identity.normalize_ticker_key`` so equivalent
    spellings (``601100.SS`` <-> ``601100.SH``, ``BRK-B`` <-> ``BRK.B``,
    ``700.HK`` <-> ``0700.HK``) and ADR / earnings_tracker aliases
    (``3690.HK`` <-> ``MPNGY``) match without maintaining a separate mapping table.
    """
    from src.dalton.coverage.identity import normalize_ticker_key

    aliases = _as_dict(entry.get("aliases"))
    keys: list[str] = []
    for raw in (
        entry.get("ticker"),
        aliases.get("earnings_tracker"),
        aliases.get("adr"),
    ):
        key = normalize_ticker_key(str(raw or ""))
        if key and key not in keys:
            keys.append(key)
    return keys


def build_merged_richard_roster(
    *,
    coverage_yaml_path: Path = DEFAULT_COVERAGE_YAML,
    earnings_universe_path: Path = DEFAULT_EARNINGS_UNIVERSE_JSON,
) -> list[dict[str, Any]]:
    """Merge the coverage YAML, supplemental weekly Core entry, and earnings universe JSON.

    Deduplicates canonical tickers via ``normalize_ticker_key`` + aliases and merges
    ``watchlist_universe.json`` ``earnings.group`` and ``aliases.earnings_tracker``
    onto the canonical company record (never copying historical ``note`` into fields
    that enter the isolated task input file).
    """
    from src.dalton.coverage.identity import normalize_ticker_key

    cov_doc = yaml.safe_load(coverage_yaml_path.read_text(encoding="utf-8")) or {}
    raw_companies = list(cov_doc.get("companies") or [])

    merged: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}

    def _register(entry: Mapping[str, Any]) -> None:
        tk = _norm_ticker(entry.get("ticker"))
        if not tk:
            return
        keys = _canonical_ticker_keys(entry)
        if not keys or any(k in by_key for k in keys):
            return
        copied = copy.deepcopy(dict(entry))
        copied["ticker"] = tk
        copied["tier"] = str(copied.get("tier") or "watch").strip().lower()
        merged.append(copied)
        for k in keys:
            by_key[k] = copied

    for item in raw_companies:
        if isinstance(item, Mapping):
            _register(item)

    for supp in _SUPPLEMENTAL_WEEKLY_COMPANIES:
        _register(supp)

    earn_rows = json.loads(earnings_universe_path.read_text(encoding="utf-8"))
    if not isinstance(earn_rows, list):
        raise ValueError(f"Expected list in {earnings_universe_path}")

    for erow in earn_rows:
        if not isinstance(erow, Mapping):
            continue
        etk = _norm_ticker(erow.get("ticker"))
        if not etk:
            continue
        group = str(erow.get("group") or "").strip().upper()
        name = str(erow.get("name") or etk).strip()

        ekey = normalize_ticker_key(etk)
        target = by_key.get(ekey) if ekey else None
        if target is not None:
            aliases = (
                dict(target.get("aliases") or {})
                if isinstance(target.get("aliases"), Mapping)
                else {}
            )
            if not aliases.get("earnings_tracker"):
                aliases["earnings_tracker"] = etk
            target["aliases"] = aliases
            if ekey:
                by_key[ekey] = target
            earnings = (
                dict(target.get("earnings") or {})
                if isinstance(target.get("earnings"), Mapping)
                else {}
            )
            if group and not earnings.get("group"):
                earnings["group"] = group
            enote = str(erow.get("note") or "").strip()
            if enote and not earnings.get("note"):
                earnings["note"] = enote
            target["earnings"] = earnings
            continue

        # Entry present only in watchlist_universe.json -> append with derived tier
        inferred_tier = "core" if group == "A" else "watch"
        inferred_market = (
            "HK"
            if etk.endswith(".HK")
            else ("CN" if etk.endswith((".SH", ".SS", ".SZ")) else "US")
        )
        new_entry = {
            "ticker": etk,
            "name": name,
            "tier": inferred_tier,
            "market": inferred_market,
            "peer_group": "default",
            "sheet_section": "Core" if inferred_tier == "core" else "Watch",
            "peers": [],
            "etfs": [],
            "aliases": {
                "search_names": [name, etk] if name != etk else [etk],
                "earnings_tracker": etk,
            },
            "earnings": {
                "group": group or ("A" if inferred_tier == "core" else "B"),
                **({"note": str(erow.get("note")).strip()} if str(erow.get("note") or "").strip() else {}),
            },
            "coverage_stage": "legacy_imported",
        }
        _register(new_entry)

    for entry in merged:
        top_note = str(entry.get("note") or "").strip()
        earnings = dict(entry.get("earnings") or {}) if isinstance(entry.get("earnings"), Mapping) else {}
        if top_note and not earnings.get("note") and not earnings.get("fiscal_year_end"):
            earnings["note"] = top_note
            entry["earnings"] = earnings
        entry["note"] = None

    return merged


def plan_coverage_changes(
    merged_roster: Sequence[Mapping[str, Any]],
    existing_rows: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Compare ``merged_roster`` against existing ``dalton_coverage`` rows.

    Matches existing tickers using ``normalize_ticker_key`` plus ``aliases``
    (``earnings_tracker`` / ``adr``) so equivalent spellings (``601100.SS``/``601100.SH``,
    ``BRK-B``/``BRK.B``, ``3690.HK``/``MPNGY``) are recognized as the same company.

    Returns ``(to_insert, existing_diffs, already_existing_tickers)`` where each item
    in ``existing_diffs`` records differences in ``sheet_section``, ``earnings.group``,
    and/or ``tier`` between the historical roster and the current DB row.
    """
    existing_by_key: dict[str, Mapping[str, Any]] = {}
    for row in existing_rows:
        for k in _canonical_ticker_keys(row):
            existing_by_key.setdefault(k, row)

    to_insert: list[dict[str, Any]] = []
    existing_diffs: list[dict[str, Any]] = []
    already_existing: list[str] = []

    for entry in merged_roster:
        tk = _norm_ticker(entry.get("ticker"))
        if not tk:
            continue
        cur_row = next(
            (existing_by_key[k] for k in _canonical_ticker_keys(entry) if k in existing_by_key),
            None,
        )
        if cur_row is None:
            to_insert.append(copy.deepcopy(dict(entry)))
            continue

        cur_ticker = _norm_ticker(cur_row.get("ticker")) or tk
        already_existing.append(tk)
        cur_extra = _as_dict(cur_row.get("extra"))
        cur_earnings = _as_dict(cur_row.get("earnings"))
        hist_earnings = _as_dict(entry.get("earnings"))

        cur_section = str(cur_extra.get("sheet_section") or "").strip() or None
        hist_section = str(entry.get("sheet_section") or "").strip() or None
        cur_group = str(cur_earnings.get("group") or "").strip().upper() or None
        hist_group = str(hist_earnings.get("group") or "").strip().upper() or None
        cur_tier = str(cur_row.get("tier") or "watch").strip().lower()
        hist_tier = str(entry.get("tier") or "watch").strip().lower()

        section_diff = (
            {"current": cur_section, "historical": hist_section}
            if hist_section and cur_section != hist_section
            else None
        )
        group_diff = (
            {"current": cur_group, "historical": hist_group}
            if hist_group and cur_group != hist_group
            else None
        )
        tier_diff = (
            {"current": cur_tier, "historical": hist_tier}
            if cur_tier != hist_tier
            else None
        )
        # The earnings ledger and calendar titles key on the historical tracker
        # ticker (e.g. 0700.HK); an existing row stored as 700.HK must carry it
        # as an alias, or the weekly scan would create a second event.
        cur_aliases = _as_dict(cur_row.get("aliases"))
        hist_tracker = (
            str(_as_dict(entry.get("aliases")).get("earnings_tracker") or entry.get("ticker") or "")
            .strip()
            .upper()
        )
        alias_diff = (
            {"current": None, "historical": hist_tracker}
            if hist_tracker
            # empty, or the default the watchlist writes (the row's own ticker)
            and str(cur_aliases.get("earnings_tracker") or "").strip().upper() in ("", cur_ticker)
            and hist_tracker != cur_ticker
            else None
        )
        hist_note = str(hist_earnings.get("note") or "").strip()
        note_diff = (
            {"current": None, "historical": hist_note}
            if hist_note
            and not str(cur_earnings.get("note") or "").strip()
            and not str(cur_earnings.get("fiscal_year_end") or "").strip()
            else None
        )
        if section_diff or group_diff or tier_diff or alias_diff or note_diff:
            existing_diffs.append(
                {
                    "ticker": tk,
                    "existing_ticker": cur_ticker,
                    "sheet_section": section_diff,
                    "earnings_group": group_diff,
                    "tier": tier_diff,
                    "earnings_tracker_alias": alias_diff,
                    "earnings_note": note_diff,
                    "will_align_metadata": bool(section_diff or group_diff or alias_diff or note_diff),
                }
            )

    return to_insert, existing_diffs, already_existing


def resolve_explicit_target_automations(
    company_rows: Sequence[Mapping[str, Any]],
    *,
    coverage_automation_id: str,
    earnings_automation_id: str,
) -> dict[str, dict[str, Any] | None]:
    """Resolve the DB rows strictly by explicitly supplied automation UUIDs."""
    cov_id = str(coverage_automation_id or "").strip()
    earn_id = str(earnings_automation_id or "").strip()
    if not cov_id or not earn_id:
        raise ValueError(
            "Both --coverage-automation-id and --earnings-automation-id are required"
        )
    by_id = {str(r.get("automation_id") or "").strip(): dict(r) for r in company_rows}
    return {
        "richard_coverage_weekly": by_id.get(cov_id),
        "richard_earnings": by_id.get(earn_id),
    }


def update_local_automation_files(
    automations_dir: Path,
    owner_user_id: str,
    *,
    apply: bool,
) -> list[dict[str, Any]]:
    """Optionally inspect or patch local mirror files ``richard-2.json`` and ``richard.json``."""
    results: list[dict[str, Any]] = []
    for spec in TARGET_AUTOMATION_SPECS:
        file_path = automations_dir / str(spec["file_name"])
        if not file_path.is_file():
            results.append(
                {
                    "file": str(file_path),
                    "found": False,
                    "changed": False,
                }
            )
            continue
        doc = json.loads(file_path.read_text(encoding="utf-8"))
        meta = dict(doc.get("metadata") or {}) if isinstance(doc.get("metadata"), dict) else {}
        old_owner = str(meta.get("watchlist_owner_user_id") or "").strip() or None
        changed = old_owner != owner_user_id
        if apply and changed:
            meta["watchlist_owner_user_id"] = owner_user_id
            doc["metadata"] = meta
            file_path.write_text(
                json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        results.append(
            {
                "file": str(file_path),
                "found": True,
                "old_owner_user_id": old_owner,
                "new_owner_user_id": owner_user_id,
                "changed": changed,
                "applied": bool(apply and changed),
            }
        )
    return results


async def run_seed_and_bind(
    *,
    owner_user_id: str,
    coverage_automation_id: str,
    earnings_automation_id: str,
    apply: bool,
    coverage_yaml_path: Path = DEFAULT_COVERAGE_YAML,
    earnings_universe_path: Path = DEFAULT_EARNINGS_UNIVERSE_JSON,
    automations_dir: Path | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Plan (``apply=False``) or execute (``apply=True``) the Batch 4 Richard watchlist seed & bind."""
    from psycopg.rows import dict_row
    from psycopg.types.json import Json

    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
    from src.dalton.coverage.models import company_to_row
    from src.dalton.database import coverage as coverage_db
    from src.dalton.database.company_automations import prepare_update_history_columns
    from src.dalton.watchlist.task_owner import (
        WATCHLIST_OWNER_METADATA_KEY,
        validate_watchlist_owner_candidate,
    )
    from src.server.database.automation import AUTOMATION_COLUMNS
    from src.server.database.pool import get_db_connection, get_or_create_pool

    uid = str(owner_user_id or "").strip()
    if not uid:
        raise ValueError("--owner-user-id is required")
    cov_auto_id = str(coverage_automation_id or "").strip()
    earn_auto_id = str(earnings_automation_id or "").strip()
    if not cov_auto_id:
        raise ValueError("--coverage-automation-id is required")
    if not earn_auto_id:
        raise ValueError("--earnings-automation-id is required")

    merged_roster = build_merged_richard_roster(
        coverage_yaml_path=coverage_yaml_path,
        earnings_universe_path=earnings_universe_path,
    )

    async def _run_in_conn(db_conn: Any) -> dict[str, Any]:
        resolution = await validate_watchlist_owner_candidate(uid, conn=db_conn)
        if not resolution.is_valid:
            raise ValueError(
                f"Invalid --owner-user-id {uid!r}: must be an active admin or internal user "
                f"(status={resolution.status}, reason={resolution.reason})"
            )

        existing_rows = await coverage_db.list_coverage_rows(uid, conn=db_conn)
        to_insert, existing_diffs, already_existing = plan_coverage_changes(
            merged_roster, existing_rows
        )

        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {AUTOMATION_COLUMNS}, audit_history
                FROM automations
                WHERE deleted_at IS NULL
                  AND scope = 'company'
                  AND user_id = %s
                ORDER BY created_at ASC, automation_id ASC
                """,
                (COMPANY_SYSTEM_USER_ID,),
            )
            company_rows = [dict(r) for r in (await cur.fetchall() or [])]

        matched = resolve_explicit_target_automations(
            company_rows,
            coverage_automation_id=cov_auto_id,
            earnings_automation_id=earn_auto_id,
        )

        inserted_count = 0
        aligned_existing_tickers: list[str] = []
        if apply:
            await coverage_db.acquire_coverage_advisory_lock(db_conn, uid)
            # Re-check under advisory lock so existing rows' tiers are never overwritten.
            locked_rows = await coverage_db.list_coverage_rows(uid, conn=db_conn)
            locked_to_insert, locked_diffs, _ = plan_coverage_changes(
                merged_roster, locked_rows
            )
            if locked_to_insert:
                missing_db_rows = [
                    company_to_row(entry, user_id=uid, source="seed")
                    for entry in locked_to_insert
                ]
                await coverage_db.upsert_coverage_rows(uid, missing_db_rows, conn=db_conn)
                inserted_count = len(missing_db_rows)

            locked_by_ticker = {
                _norm_ticker(r.get("ticker")): r
                for r in locked_rows
                if _norm_ticker(r.get("ticker"))
            }
            for diff in locked_diffs:
                if not diff.get("will_align_metadata"):
                    continue
                db_tk = str(diff.get("existing_ticker") or diff["ticker"])
                cur_row = locked_by_ticker.get(db_tk)
                if cur_row is None:
                    continue
                next_extra = _as_dict(cur_row.get("extra"))
                next_earnings = _as_dict(cur_row.get("earnings"))
                if diff.get("sheet_section"):
                    next_extra["sheet_section"] = diff["sheet_section"]["historical"]
                if diff.get("earnings_group"):
                    next_earnings["group"] = diff["earnings_group"]["historical"]
                if diff.get("earnings_note"):
                    next_earnings["note"] = diff["earnings_note"]["historical"]
                next_aliases = _as_dict(cur_row.get("aliases"))
                if diff.get("earnings_tracker_alias"):
                    next_aliases["earnings_tracker"] = diff["earnings_tracker_alias"]["historical"]
                async with db_conn.cursor() as cur:
                    await cur.execute(
                        """
                        UPDATE dalton_coverage
                        SET extra = %s::jsonb,
                            earnings = %s::jsonb,
                            aliases = %s::jsonb,
                            updated_at = NOW()
                        WHERE user_id = %s AND ticker = %s
                        """,
                        (
                            json.dumps(next_extra, ensure_ascii=False),
                            json.dumps(next_earnings, ensure_ascii=False),
                            json.dumps(next_aliases, ensure_ascii=False),
                            uid,
                            db_tk,
                        ),
                    )
                aligned_existing_tickers.append(db_tk)

        explicit_ids_by_key = {
            "richard_coverage_weekly": cov_auto_id,
            "richard_earnings": earn_auto_id,
        }
        automation_plans: list[dict[str, Any]] = []
        changed_at_iso = datetime.now(UTC).isoformat()
        for spec in TARGET_AUTOMATION_SPECS:
            key = str(spec["key"])
            requested_id = explicit_ids_by_key[key]
            row = matched.get(key)
            if row is None:
                if apply:
                    raise ValueError(
                        f"Company automation {requested_id!r} ({key}) not found in DB"
                    )
                automation_plans.append(
                    {
                        "key": key,
                        "file_name": spec["file_name"],
                        "report_profile": spec["report_profile"],
                        "found": False,
                        "automation_id": requested_id,
                        "name": None,
                        "old_owner_user_id": None,
                        "new_owner_user_id": uid,
                        "changed": False,
                        "applied": False,
                    }
                )
                continue

            auto_id = str(row["automation_id"])
            old_meta = (
                dict(row.get("metadata") or {})
                if isinstance(row.get("metadata"), Mapping)
                else {}
            )
            old_owner = str(old_meta.get(WATCHLIST_OWNER_METADATA_KEY) or "").strip() or None
            changed = old_owner != uid
            applied_binding = False

            if apply and changed:
                async with db_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        f"""
                        SELECT {AUTOMATION_COLUMNS}, audit_history
                        FROM automations
                        WHERE automation_id = %s::uuid
                          AND user_id = %s
                          AND scope = 'company'
                          AND deleted_at IS NULL
                        FOR UPDATE
                        """,
                        (auto_id, COMPANY_SYSTEM_USER_ID),
                    )
                    locked_row = await cur.fetchone()
                    if locked_row is None:
                        raise RuntimeError(f"Company automation {auto_id} disappeared under lock")
                    locked_dict = dict(locked_row)
                    locked_meta = (
                        dict(locked_dict.get("metadata") or {})
                        if isinstance(locked_dict.get("metadata"), Mapping)
                        else {}
                    )
                    locked_old_owner = (
                        str(locked_meta.get(WATCHLIST_OWNER_METADATA_KEY) or "").strip() or None
                    )
                    if locked_old_owner != uid:
                        new_meta = dict(locked_meta)
                        new_meta[WATCHLIST_OWNER_METADATA_KEY] = uid
                        hist_cols, is_noop = await prepare_update_history_columns(
                            locked_dict,
                            {"metadata": new_meta},
                            actor_user_id=OPS_ACTOR_USER_ID,
                            action=BIND_ACTION,
                            skip_if_unchanged=True,
                            pref_row={},
                            changed_at_iso=changed_at_iso,
                            conn=db_conn,
                        )
                        if not is_noop:
                            await cur.execute(
                                """
                                UPDATE automations
                                SET metadata = %s,
                                    config_version = %s,
                                    active_version = %s,
                                    updated_by = %s,
                                    audit_history = %s,
                                    updated_at = NOW()
                                WHERE automation_id = %s::uuid
                                """,
                                (
                                    Json(new_meta),
                                    hist_cols["config_version"],
                                    hist_cols["active_version"],
                                    hist_cols["updated_by"],
                                    Json(hist_cols["audit_history"]),
                                    auto_id,
                                ),
                            )
                            applied_binding = True

            automation_plans.append(
                {
                    "key": key,
                    "file_name": spec["file_name"],
                    "report_profile": spec["report_profile"],
                    "found": True,
                    "automation_id": auto_id,
                    "name": row.get("name"),
                    "old_owner_user_id": old_owner,
                    "new_owner_user_id": uid,
                    "changed": changed,
                    "applied": applied_binding,
                }
            )

        local_file_results = (
            update_local_automation_files(automations_dir, uid, apply=apply)
            if automations_dir is not None
            else []
        )

        return {
            "ok": True,
            "mode": "apply" if apply else "dry_run",
            "owner_user_id": uid,
            "roster_total": len(merged_roster),
            "existing_count": len(already_existing),
            "existing_diffs": existing_diffs,
            "aligned_existing_count": len(aligned_existing_tickers),
            "aligned_existing_tickers": aligned_existing_tickers,
            "to_add_count": len(to_insert),
            "inserted_count": inserted_count,
            "to_add": [
                {
                    "ticker": e["ticker"],
                    "name": e.get("name"),
                    "tier": e.get("tier"),
                    "sheet_section": e.get("sheet_section"),
                    "earnings_group": _as_dict(e.get("earnings")).get("group"),
                }
                for e in to_insert
            ],
            "automations": automation_plans,
            "local_files": local_file_results,
        }

    if conn is not None:
        return await _run_in_conn(conn)

    pool = get_or_create_pool()
    opened_here = False
    if pool.closed:
        await pool.open()
        opened_here = True
    try:
        async with get_db_connection() as db_conn:
            if apply:
                async with db_conn.transaction():
                    result = await _run_in_conn(db_conn)
            else:
                result = await _run_in_conn(db_conn)

        if apply and (
            result.get("inserted_count", 0) > 0 or result.get("aligned_existing_count", 0) > 0
        ):
            try:
                from src.dalton.coverage.service import sync_user_coverage_to_home

                result["home_yaml_synced"] = bool(await sync_user_coverage_to_home(uid))
            except Exception as exc:
                result["home_yaml_synced"] = False
                result["home_yaml_sync_error"] = type(exc).__name__
        return result
    finally:
        if opened_here:
            await pool.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Watchlist Batch 4 one-time prod seed & bind for Richard coverage weekly "
            "(richard-2.json) and Richard earnings scan (richard.json). "
            "Runs in --dry-run mode by default; pass --apply to write."
        )
    )
    parser.add_argument(
        "--owner-user-id",
        required=True,
        help="Target active internal/admin user_id (never hardcoded in script).",
    )
    parser.add_argument(
        "--coverage-automation-id",
        required=True,
        help="Explicit automation UUID for richard-2.json (richard-coverage-weekly).",
    )
    parser.add_argument(
        "--earnings-automation-id",
        required=True,
        help="Explicit automation UUID for richard.json (richard-earnings).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Preview missing tickers, existing diffs, and automation bindings without writing (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help=(
            "Insert missing tickers, align sheet_section & earnings.group on existing rows "
            "(keeping existing tiers untouched), and bind metadata.watchlist_owner_user_id."
        ),
    )
    parser.add_argument(
        "--automations-dir",
        default=None,
        help="Optional directory containing local richard-2.json and richard.json files to patch.",
    )
    parser.add_argument(
        "--coverage-yaml",
        default=str(DEFAULT_COVERAGE_YAML),
        help="Path to historical coverage.yaml seed file.",
    )
    parser.add_argument(
        "--earnings-universe",
        default=str(DEFAULT_EARNINGS_UNIVERSE_JSON),
        help="Path to historical dalton-richard-earnings watchlist_universe.json.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    return parser


def _print_human_summary(result: Mapping[str, Any]) -> None:
    mode = result.get("mode")
    print(f"[watchlist_b4_seed_richard] mode={mode} owner_user_id={result.get('owner_user_id')}")
    print(
        f"  merged_roster={result.get('roster_total')} "
        f"existing={result.get('existing_count')} "
        f"existing_diffs={len(result.get('existing_diffs') or [])} "
        f"aligned_existing={result.get('aligned_existing_count')} "
        f"to_add={result.get('to_add_count')} "
        f"inserted={result.get('inserted_count')}"
    )
    to_add = result.get("to_add") or []
    if to_add:
        print("  entries to add (ticker | tier | sheet_section | earnings_group | name):")
        for item in to_add:
            print(
                f"    + {item['ticker']:10s} | {str(item.get('tier') or ''):5s} | "
                f"{str(item.get('sheet_section') or '-'):16s} | "
                f"{str(item.get('earnings_group') or '-'):2s} | {item.get('name') or ''}"
            )
    else:
        print("  entries to add: (none — all merged tickers already exist)")

    diffs = result.get("existing_diffs") or []
    if diffs:
        print("  existing ticker diffs (sheet_section & earnings.group align on --apply; tier kept as-is):")
        for d in diffs:
            parts: list[str] = []
            if d.get("sheet_section"):
                ss = d["sheet_section"]
                parts.append(f"sheet_section: {ss['current']!r} -> {ss['historical']!r}")
            if d.get("earnings_group"):
                eg = d["earnings_group"]
                parts.append(f"earnings.group: {eg['current']!r} -> {eg['historical']!r}")
            if d.get("tier"):
                td = d["tier"]
                parts.append(
                    f"tier: {td['current']!r} (historical {td['historical']!r}, KEPT UNTOUCHED)"
                )
            print(f"    ~ {d['ticker']:10s} | " + "; ".join(parts))

    print("  target company automations:")
    for auto in result.get("automations") or []:
        status = (
            f"id={auto['automation_id']} name={auto.get('name')!r} "
            f"owner: {auto.get('old_owner_user_id')!r} -> {auto.get('new_owner_user_id')!r} "
            f"changed={auto.get('changed')} applied={auto.get('applied')}"
            if auto.get("found")
            else f"NOT FOUND (requested id={auto.get('automation_id')})"
        )
        print(f"    - {auto['file_name']} ({auto['report_profile']}): {status}")

    for lf in result.get("local_files") or []:
        print(
            f"    - local file {lf['file']}: found={lf['found']} "
            f"changed={lf.get('changed')} applied={lf.get('applied')}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    apply_mode = bool(args.apply)
    result = asyncio.run(
        run_seed_and_bind(
            owner_user_id=args.owner_user_id,
            coverage_automation_id=args.coverage_automation_id,
            earnings_automation_id=args.earnings_automation_id,
            apply=apply_mode,
            coverage_yaml_path=Path(args.coverage_yaml),
            earnings_universe_path=Path(args.earnings_universe),
            automations_dir=Path(args.automations_dir) if args.automations_dir else None,
        )
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
