"""Configurable odds hurdles: yaml defaults -> team value -> external member's own (三-58 step 1)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from typing import Any
from unittest.mock import create_autospec

import psycopg
from psycopg.errors import ExternalRoutineInvocationException
import pytest

from src.dalton import access_tiers
from src.dalton import mandate as mod
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingValidationError,
)
from src.dalton.knowledge import reconcile
from src.dalton.knowledge.ops import apply_ops
from src.dalton.knowledge.scenario_math import evaluate_underwriting, resolve_hurdles
from src.dalton.settings import (
    DaltonMandateSettings,
    _yaml_mandate_defaults,
    get_dalton_mandate_settings,
)
from src.server.database import workspace as ws_db
from tests.unit.dalton.test_scenario_math_and_schema_v2 import _sample_v2_thesis

_ADMIN = "00000000-0000-0000-0000-000000000001"
_EXTERNAL = "00000000-0000-0000-0000-0000000000e1"
_INTERNAL = "00000000-0000-0000-0000-0000000000a1"
_NOW = datetime(2026, 10, 18, 12, 0, tzinfo=timezone.utc)
_REAL_GET_WORKSPACE = ws_db.get_workspace
_REAL_CLASSIFY_OWNER_TIER = access_tiers.classify_owner_tier
_REAL_GET_EFFECTIVE = mod.get_effective_mandate


class _Store:
    def __init__(self) -> None:
        self.revision = 0
        self.rows: dict[str, str] = {}
        self.audit: list[tuple[Any, ...]] = []
        self.fail_decrypt = False

    def conn(self) -> psycopg.AsyncConnection[Any]:
        conn = create_autospec(psycopg.AsyncConnection, instance=True)
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        state: dict[str, Any] = {"row": None}

        async def _execute(sql: str, params: Any = None) -> None:
            norm = " ".join(str(sql).split())
            state["row"] = None
            if "pg_advisory_xact_lock" in norm or "INSERT INTO dalton_deployment_settings_meta" in norm:
                return
            if "SELECT revision FROM dalton_deployment_settings_meta" in norm:
                state["row"] = (self.revision,)
            elif "SELECT 1 FROM deployment_settings" in norm:
                state["row"] = (1,) if params[0] in self.rows else None
            elif "SELECT pgp_sym_decrypt" in norm:
                if self.fail_decrypt:
                    raise ExternalRoutineInvocationException("wrong key")
                name = params[1]
                if name in self.rows:
                    state["row"] = (self.rows[name], _NOW)
            elif "INSERT INTO deployment_settings" in norm:
                self.rows[params[0]] = params[1]
            elif "DELETE FROM deployment_settings" in norm:
                self.rows.pop(params[0], None)
            elif "UPDATE dalton_deployment_settings_meta" in norm:
                self.revision = int(params[0])
            elif "INSERT INTO dalton_deployment_settings_audit" in norm:
                self.audit.append(tuple(params))
            else:
                raise AssertionError(f"Unexpected SQL: {norm}")

        cur.execute.side_effect = _execute
        cur.fetchone.side_effect = lambda: state["row"]

        @asynccontextmanager
        async def _cursor_cm(*_a: Any, **_k: Any):
            yield cur

        @asynccontextmanager
        async def _txn_cm():
            yield None

        conn.cursor.side_effect = _cursor_cm
        conn.transaction.side_effect = _txn_cm
        return conn


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-encryption-key-32-bytes-long")
    mod.invalidate_mandate_cache()
    st = _Store()

    @asynccontextmanager
    async def _fake_db():
        yield st.conn()

    monkeypatch.setattr(mod, "get_db_connection", _fake_db)
    yield st
    mod.invalidate_mandate_cache()


def _wire_owner(monkeypatch: pytest.MonkeyPatch, owner: str, tier: str) -> None:
    get_ws = create_autospec(_REAL_GET_WORKSPACE, return_value={"user_id": owner})
    monkeypatch.setattr(ws_db, "get_workspace", get_ws)
    classify = create_autospec(_REAL_CLASSIFY_OWNER_TIER, return_value=tier)
    monkeypatch.setattr(access_tiers, "classify_owner_tier", classify)


def test_yaml_is_the_only_default_table() -> None:
    yaml_mandate = _yaml_mandate_defaults()
    assert set(yaml_mandate) == set(DaltonMandateSettings.model_fields)
    assert DaltonMandateSettings().model_dump() == yaml_mandate
    assert get_dalton_mandate_settings().model_dump() == yaml_mandate


@pytest.mark.asyncio
async def test_no_db_value_equals_dalton_yaml(store: _Store) -> None:
    effective = await mod.get_effective_mandate()
    assert effective.model_dump() == _yaml_mandate_defaults()


@pytest.mark.asyncio
async def test_core_profile_uses_same_path(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    from src.dalton.settings import get_dalton_config

    monkeypatch.setenv("DALTON_PROFILE", "core")
    get_dalton_config.cache_clear()
    try:
        await mod.write_team_mandate(
            {"long_hurdle_annual": 0.18}, expected_revision=0, actor_user_id=_ADMIN
        )
        effective = await mod.get_effective_mandate()
        assert effective.long_hurdle_annual == pytest.approx(0.18)
        assert effective.short_hurdle_annual == pytest.approx(_yaml_mandate_defaults()["short_hurdle_annual"])
    finally:
        get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_team_write_versions_audits_and_changes_new_snapshot(store: _Store) -> None:
    res = await mod.write_team_mandate(
        {"long_hurdle_annual": 0.20, "anchor_stale_days": 30},
        expected_revision=0,
        actor_user_id=_ADMIN,
        client_ip="127.0.0.1",
    )
    assert res.changed and res.revision == 1
    assert json.loads(store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY]) == {
        "anchor_stale_days": 30,
        "long_hurdle_annual": 0.20,
    }
    assert store.audit[-1][2:5] == (mod.UNDERWRITING_MANDATE_SETTING_KEY, "set", "unset")

    with pytest.raises(DeploymentSettingConflictError):
        await mod.write_team_mandate({}, expected_revision=0, actor_user_id=_ADMIN)

    effective = await mod.get_effective_mandate()
    assert effective.long_hurdle_annual == pytest.approx(0.20)
    assert effective.anchor_stale_days == 30

    doc, _ = apply_ops(
        "thesis",
        None,
        [{"op": "create", "value": _sample_v2_thesis()}],
        reason="init",
        now=_NOW,
        mandate=effective,
    )
    hurdles = doc["underwriting"]["hurdles"]
    assert set(DaltonMandateSettings.model_fields) <= set(hurdles)
    assert hurdles["long_hurdle_annual"] == pytest.approx(0.20)
    assert hurdles["anchor_stale_days"] == 30
    # P0 = 100, T = 12m: H_L follows the new 20% hurdle instead of the yaml 15%.
    assert evaluate_underwriting(doc)["hurdles"]["H_L"] == pytest.approx(120.0)

    cleared = await mod.write_team_mandate({}, expected_revision=1, actor_user_id=_ADMIN)
    assert cleared.changed and mod.UNDERWRITING_MANDATE_SETTING_KEY not in store.rows
    assert store.audit[-1][3] == "clear"


@pytest.mark.asyncio
async def test_saved_version_keeps_snapshot_next_update_takes_effective(store: _Store) -> None:
    doc, _ = apply_ops(
        "thesis", None, [{"op": "create", "value": _sample_v2_thesis()}], reason="init", now=_NOW
    )
    assert doc["underwriting"]["hurdles"]["long_hurdle_annual"] == pytest.approx(0.15)

    await mod.write_team_mandate(
        {"long_hurdle_annual": 0.30}, expected_revision=0, actor_user_id=_ADMIN
    )
    effective = await mod.get_effective_mandate()
    assert resolve_hurdles(doc["underwriting"])["long_hurdle_annual"] == pytest.approx(0.15)
    assert evaluate_underwriting(doc)["hurdles"]["H_L"] == pytest.approx(115.0)

    updated, _ = apply_ops(
        "thesis",
        doc,
        [{"op": "set", "path": "/house_view/horizon_months", "value": 18}],
        reason="extend",
        now=_NOW,
        mandate=effective,
    )
    # User decision 12-09: the next update uses the hurdles in effect now; the saved version is untouched.
    assert updated["underwriting"]["hurdles"]["long_hurdle_annual"] == pytest.approx(0.30)
    assert doc["underwriting"]["hurdles"]["long_hurdle_annual"] == pytest.approx(0.15)


def test_old_snapshot_missing_keys_fall_back_to_yaml() -> None:
    uw = {"hurdles": {"long_hurdle_annual": 0.12, "horizon_months": 12}}
    resolved = resolve_hurdles(uw)
    assert resolved["long_hurdle_annual"] == pytest.approx(0.12)
    for key in ("call_hurdle_annual", "max_entry_distance", "anchor_stale_days", "anchor_stale_move"):
        assert resolved[key] == pytest.approx(float(_yaml_mandate_defaults()[key]))
    snap = {"hurdles": {"anchor_stale_days": 3, "anchor_stale_move": 0.05}}
    assert resolve_hurdles(snap)["anchor_stale_days"] == 3.0
    assert resolve_hurdles(snap)["anchor_stale_move"] == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_external_member_workspace_uses_own_then_team(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    await mod.write_team_mandate(
        {"long_hurdle_annual": 0.18, "min_total_return": 0.12},
        expected_revision=0,
        actor_user_id=_ADMIN,
    )
    await mod.write_user_mandate(
        _EXTERNAL, {"long_hurdle_annual": 0.25}, expected_revision=1, actor_user_id=_EXTERNAL
    )
    assert mod.user_mandate_setting_key(_EXTERNAL) in store.rows

    _wire_owner(monkeypatch, _EXTERNAL, "external")
    ext = await mod.get_effective_mandate("ws-ext")
    assert ext.long_hurdle_annual == pytest.approx(0.25)
    assert ext.min_total_return == pytest.approx(0.12)

    mod.invalidate_mandate_cache()
    _wire_owner(monkeypatch, _INTERNAL, "internal")
    internal = await mod.get_effective_mandate("ws-int")
    assert internal.long_hurdle_annual == pytest.approx(0.18)


@pytest.mark.asyncio
async def test_invalid_values_rejected(store: _Store) -> None:
    with pytest.raises(DeploymentSettingValidationError):
        await mod.write_team_mandate(
            {"long_hurdle_annual": -0.1}, expected_revision=0, actor_user_id=_ADMIN
        )
    with pytest.raises(DeploymentSettingValidationError):
        await mod.write_team_mandate({"bogus": 1}, expected_revision=0, actor_user_id=_ADMIN)
    assert store.revision == 0


def _thesis_with_old_snapshot(hurdles: dict[str, Any] | None) -> dict[str, Any]:
    doc, _ = apply_ops(
        "thesis", None, [{"op": "create", "value": _sample_v2_thesis()}], reason="init", now=_NOW
    )
    if hurdles is None:
        doc["underwriting"].pop("hurdles", None)
    else:
        doc["underwriting"]["hurdles"] = hurdles
    return doc


@pytest.mark.asyncio
async def test_old_four_key_snapshot_edit_takes_effective_values(store: _Store) -> None:
    old = _thesis_with_old_snapshot(
        {
            "long_hurdle_annual": 0.15,
            "short_hurdle_annual": 0.20,
            "min_total_return": 0.10,
            "max_adverse_move_act_now": 0.25,
            "horizon_months": 12,
        }
    )
    before = evaluate_underwriting(old)
    await mod.write_team_mandate(
        {"anchor_stale_days": 3, "long_hurdle_annual": 0.30},
        expected_revision=0,
        actor_user_id=_ADMIN,
    )
    team = await mod.get_effective_mandate()
    edited, _ = apply_ops(
        "thesis",
        old,
        [{"op": "set", "path": "/one_liner", "value": "Edited one-liner."}],
        reason="edit",
        now=_NOW,
        mandate=team,
    )
    hurdles = edited["underwriting"]["hurdles"]
    assert hurdles["anchor_stale_days"] == 3
    assert hurdles["long_hurdle_annual"] == pytest.approx(0.30)
    assert set(DaltonMandateSettings.model_fields) <= set(hurdles)
    # P0 = 100, T = 12m: the edit is judged by the team's 30%; the old version still by its 15%.
    assert evaluate_underwriting(edited)["hurdles"]["H_L"] == pytest.approx(130.0)
    assert evaluate_underwriting(old)["hurdles"]["H_L"] == pytest.approx(before["hurdles"]["H_L"])


def test_existing_thesis_without_hurdles_gets_effective_table() -> None:
    old = _thesis_with_old_snapshot(None)
    team = DaltonMandateSettings.model_validate({"long_hurdle_annual": 0.3})
    edited, _ = apply_ops(
        "thesis",
        old,
        [{"op": "set", "path": "/one_liner", "value": "Edited."}],
        reason="edit",
        now=_NOW,
        mandate=team,
    )
    assert {k: v for k, v in edited["underwriting"]["hurdles"].items() if k != "horizon_months"} == (
        team.model_dump()
    )


def test_submitted_hurdles_are_ignored() -> None:
    team = DaltonMandateSettings.model_validate({"long_hurdle_annual": 0.2})
    submitted = _sample_v2_thesis()
    submitted["underwriting"]["hurdles"] = {"long_hurdle_annual": 0.01, "max_entry_distance": 0.9}
    created, _ = apply_ops(
        "thesis", None, [{"op": "create", "value": submitted}], reason="init", now=_NOW, mandate=team
    )
    assert created["underwriting"]["hurdles"]["long_hurdle_annual"] == pytest.approx(0.2)
    assert created["underwriting"]["hurdles"]["max_entry_distance"] == pytest.approx(0.25)

    edited, _ = apply_ops(
        "thesis",
        created,
        [{"op": "set", "path": "/underwriting/hurdles/long_hurdle_annual", "value": 0.01}],
        reason="loosen",
        now=_NOW,
        mandate=team,
    )
    assert edited["underwriting"]["hurdles"]["long_hurdle_annual"] == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_reconcile_direct_edit_uses_same_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    team = DaltonMandateSettings.model_validate({"long_hurdle_annual": 0.2})
    get_eff = create_autospec(_REAL_GET_EFFECTIVE, return_value=team)
    monkeypatch.setattr(mod, "get_effective_mandate", get_eff)

    old = _thesis_with_old_snapshot(None)
    old["underwriting"]["hurdles"] = {"long_hurdle_annual": 0.12, "horizon_months": 12}
    edited = json.loads(json.dumps(old))
    edited["underwriting"]["hurdles"]["long_hurdle_annual"] = 0.01
    await reconcile._apply_thesis_hurdles(edited, "ws-1")
    assert edited["underwriting"]["hurdles"]["long_hurdle_annual"] == pytest.approx(0.2)
    get_eff.assert_awaited_once_with("ws-1")


def test_reconcile_comparison_ignores_the_snapshot() -> None:
    """A file differing only in its hurdles (hand edit, or a team value changed since) is not an edit,
    so repeated passes over the same content record nothing new."""
    saved = _thesis_with_old_snapshot({"long_hurdle_annual": 0.12, "horizon_months": 12})
    file_doc = json.loads(json.dumps(saved))
    file_doc["underwriting"]["hurdles"] = {"long_hurdle_annual": 0.3}
    assert reconcile._same_file_content(file_doc, saved)
    assert file_doc["underwriting"]["hurdles"] == {"long_hurdle_annual": 0.3}  # input not mutated

    file_doc["one_liner"] = "Edited."
    assert not reconcile._same_file_content(file_doc, saved)

    # An empty ``underwriting`` added to a document without one is still an edit.
    assert not reconcile._same_file_content({"one_liner": "x", "underwriting": {}}, {"one_liner": "x"})


@pytest.mark.asyncio
async def test_unreadable_rows_raise_and_are_not_cached(store: _Store) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = "{not json"
    with pytest.raises(mod.MandateReadError):
        await mod.get_effective_mandate()
    assert mod.UNDERWRITING_MANDATE_SETTING_KEY not in mod._cache

    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = json.dumps({"long_hurdle_annual": 0.2})
    store.fail_decrypt = True
    with pytest.raises(mod.MandateReadError):
        await mod.get_effective_mandate()

    store.fail_decrypt = False
    assert (await mod.get_effective_mandate()).long_hurdle_annual == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_saved_row_without_encryption_key_raises(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = json.dumps({"long_hurdle_annual": 0.2})
    monkeypatch.delenv("BYOK_ENCRYPTION_KEY")
    with pytest.raises(mod.MandateReadError):
        await mod.get_effective_mandate()


@pytest.mark.asyncio
async def test_unknown_owner_tier_raises(store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _wire_owner(monkeypatch, _EXTERNAL, "unknown")
    with pytest.raises(mod.MandateReadError):
        await mod.get_effective_mandate("ws-x")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        {"long_hurdle_annual": 1.5},
        {"short_hurdle_annual": 2},
        {"max_entry_distance": 1.01},
        {"anchor_stale_days": 0},
        {"anchor_stale_days": 366},
        {"anchor_stale_move": -0.01},
    ],
)
async def test_out_of_range_values_rejected(store: _Store, updates: dict[str, Any]) -> None:
    with pytest.raises(DeploymentSettingValidationError):
        await mod.write_team_mandate(updates, expected_revision=0, actor_user_id=_ADMIN)
    with pytest.raises(DeploymentSettingValidationError):
        await mod.write_user_mandate(
            _EXTERNAL, updates, expected_revision=0, actor_user_id=_EXTERNAL
        )


def test_upper_bounds_keep_compounding_finite() -> None:
    from src.dalton.knowledge.scenario_math import compute_long_hurdle

    worst = DaltonMandateSettings.model_validate({"long_hurdle_annual": 1.0, "min_total_return": 1.0})
    h = compute_long_hurdle(100.0, 60, worst.long_hurdle_annual, worst.min_total_return)
    assert h == pytest.approx(3200.0)


# --- round 3 -----------------------------------------------------------------


def test_update_from_invalid_base_takes_effective_values() -> None:
    """An update whose base lacks a snapshot (an invalid latest version) still snapshots the effective values."""
    team = DaltonMandateSettings.model_validate({"long_hurdle_annual": 0.2})
    base = _thesis_with_old_snapshot({"long_hurdle_annual": 0.12, "horizon_months": 12})
    base["underwriting"].pop("hurdles")
    edited, _ = apply_ops(
        "thesis",
        base,
        [{"op": "set", "path": "/one_liner", "value": "Edited."}],
        reason="edit",
        now=_NOW,
        mandate=team,
    )
    assert edited["underwriting"]["hurdles"]["long_hurdle_annual"] == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_initial_file_import_snapshots_effective_hurdles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.knowledge import service

    team = DaltonMandateSettings.model_validate({"long_hurdle_annual": 0.2})
    monkeypatch.setattr(
        mod, "get_effective_mandate", create_autospec(_REAL_GET_EFFECTIVE, return_value=team)
    )
    monkeypatch.setattr(
        db_knowledge, "latest_version", create_autospec(db_knowledge.latest_version, return_value=None)
    )
    monkeypatch.setattr(
        db_knowledge,
        "latest_valid_version",
        create_autospec(db_knowledge.latest_valid_version, return_value=None),
    )
    inserted: list[dict[str, Any]] = []

    async def _insert(**kwargs: Any) -> dict[str, Any]:
        inserted.append(kwargs["content"])
        raise RuntimeError("stop after import")

    monkeypatch.setattr(
        db_knowledge, "insert_version", create_autospec(db_knowledge.insert_version, side_effect=_insert)
    )
    file_doc = _sample_v2_thesis()
    file_doc["underwriting"]["hurdles"] = {"long_hurdle_annual": 0.01}

    class _Backend:
        async def aread_text(self, _path: str) -> str:
            return json.dumps(file_doc)

    try:
        await service.apply_update(
            user_id=_ADMIN,
            workspace_id="ws-1",
            doc_key="thesis",
            ops=[{"op": "set", "path": "/one_liner", "value": "x"}],
            reason="r",
            base_version=None,
            backend=_Backend(),
            skip_access_check=True,
            profile="company",
        )
    except Exception:
        pass  # only the import step matters here
    assert inserted, "initial file was not imported"
    assert inserted[0]["underwriting"]["hurdles"]["long_hurdle_annual"] == pytest.approx(0.2)


def test_non_integer_horizon_does_not_abort_snapshot() -> None:
    from src.dalton.knowledge.ops import apply_hurdles_snapshot

    doc = _sample_v2_thesis()
    doc["house_view"]["horizon_months"] = "twelve"
    apply_hurdles_snapshot(doc, None)
    assert doc["underwriting"]["hurdles"]["horizon_months"] == 12


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        json.dumps({"long_hurdle_annual": 0.2}).encode(),
        memoryview(json.dumps({"long_hurdle_annual": 0.2}).encode()),
    ],
)
async def test_bytes_plaintext_is_decoded(store: _Store, raw: Any) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = raw
    assert (await mod.get_effective_mandate()).long_hurdle_annual == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_out_of_range_saved_value_raises_and_is_not_cached(store: _Store) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = json.dumps({"long_hurdle_annual": 5})
    with pytest.raises(mod.MandateReadError):
        await mod.get_effective_mandate()
    assert mod.UNDERWRITING_MANDATE_SETTING_KEY not in mod._cache


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["{not json", "[1, 2]", json.dumps({"long_hurdle_annual": 9})])
async def test_admin_can_overwrite_or_clear_damaged_row(store: _Store, bad: str) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = bad
    res = await mod.write_team_mandate(
        {"long_hurdle_annual": 0.2}, expected_revision=0, actor_user_id=_ADMIN
    )
    assert res.changed and json.loads(store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY]) == {
        "long_hurdle_annual": 0.2
    }
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = bad
    cleared = await mod.write_team_mandate({}, expected_revision=1, actor_user_id=_ADMIN)
    assert cleared.changed and mod.UNDERWRITING_MANDATE_SETTING_KEY not in store.rows
    assert store.audit[-1][3] == "clear"


@pytest.mark.asyncio
async def test_admin_can_clear_undecryptable_row(store: _Store) -> None:
    store.rows[mod.UNDERWRITING_MANDATE_SETTING_KEY] = json.dumps({"long_hurdle_annual": 0.2})
    store.fail_decrypt = True
    cleared = await mod.write_team_mandate({}, expected_revision=0, actor_user_id=_ADMIN)
    assert cleared.changed and mod.UNDERWRITING_MANDATE_SETTING_KEY not in store.rows


def test_summary_shows_hurdles_and_judges_call_by_call_hurdle() -> None:
    """The odds summary states the hurdles in use; a long conviction call reads `call_hurdle_annual`."""
    from src.dalton.tools.knowledge_tools import _format_underwriting_summary

    doc = _sample_v2_thesis()
    doc["underwriting"]["hurdles"] = {
        **get_dalton_mandate_settings().snapshot_hurdles(horizon_months=12),
        "long_hurdle_annual": 0.15,
        "call_hurdle_annual": 0.15,
        "max_adverse_move_act_now": 0.3,
    }
    same = _format_underwriting_summary(doc)
    assert "本论点使用的门槛：看多年化 15%" in same
    assert "立即行动不利波动上限 30%" in same
    assert "做多高确信推荐年化 15%（与看多门槛相同" in same
    assert "- 做多高确信推荐（按年化" not in same

    doc["underwriting"]["hurdles"]["call_hurdle_annual"] = 0.4
    higher = _format_underwriting_summary(doc)
    call_line = next(line for line in higher.splitlines() if line.startswith("- 做多高确信推荐（按年化 40%）"))
    expected_h = evaluate_underwriting(doc, mandate_overrides={"long_hurdle_annual": 0.4})["hurdles"]["H_L"]
    assert f"达标终值 {expected_h:.2f}" in call_line
    assert expected_h > evaluate_underwriting(doc)["hurdles"]["H_L"]


def test_hurdle_precision_matches_settings_page() -> None:
    """A two-decimal hurdle (23.45%) shows the same in the hurdle line, the detail and the validation error."""
    from src.dalton.knowledge.validate import validate_update
    from src.dalton.tools.knowledge_tools import _format_underwriting_summary

    doc = _sample_v2_thesis()
    doc["underwriting"]["hurdles"] = {
        **get_dalton_mandate_settings().snapshot_hurdles(horizon_months=12),
        "max_adverse_move_act_now": 0.2345,
    }
    assert evaluate_underwriting(doc)["adverse_move"]["adverse_move"] > 0.2345
    summary = _format_underwriting_summary(doc)
    assert "立即行动不利波动上限 23.45%" in summary
    assert "（上限 23.45%，满足立即行动要求：否）" in summary
    res = validate_update("thesis", None, doc, reason="act_now beyond a two-decimal limit")
    assert any("不得超过 23.45%" in e["message"] for e in res.errors)
