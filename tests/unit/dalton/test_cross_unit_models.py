"""Shared-assumption linkage between company models (coverage design §6.3, step 6).

When an owner's models registry write moves ``current`` to a new version and
a shared output's value changed, every workspace whose current model version
references that output at an older registry version gets one agenda open
question (origin ``model``). Tickers and names here are invented.
"""

from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import create_autospec

import pytest

import src.dalton.knowledge.cross_unit as cross_unit
import src.dalton.knowledge.service as svc_mod
from src.dalton.database import knowledge as db_knowledge

pytestmark = pytest.mark.usefixtures("yaml_mandate_without_db")

_REAL = {
    "find_model_refs_to_owner": cross_unit.find_model_refs_to_owner,
    "actor_can_write_workspace": cross_unit.actor_can_write_workspace,
    "_propagate_model_change": cross_unit._propagate_model_change,
    "persist_failed_linkage": cross_unit.persist_failed_linkage,
    "referencer_can_read_owner": cross_unit.referencer_can_read_owner,
}

WS_OWNER = "aaaaaaaa-0000-4000-8000-000000000001"
WS_REF_A = "aaaaaaaa-0000-4000-8000-000000000002"
WS_REF_B = "aaaaaaaa-0000-4000-8000-000000000003"
USER = "user-1"


def _owner_version(
    vid: str, value: float | None, *, unit: str = "USD_bn", shared: bool = True
) -> dict[str, Any]:
    n = int(vid[1:])
    outputs: list[dict[str, Any]] = [
        {"name": "EPS", "cell": "Model!F42", "value": 5.0, "unit": "per_share", "period": "FY2027"},
    ]
    if shared:
        ko: dict[str, Any] = {"name": "股权总价值", "cell": "DCF!G16", "unit": unit,
                              "period": "FY2027", "shared_id": "equity_value"}
        if value is not None:
            ko["value"] = value
        outputs.insert(0, ko)
    return {
        "id": vid,
        "path": f"model/QZX-model-v{n:02d}.xlsx",
        "created_at": f"2026-11-{n:02d}T12:00:00Z",
        "reason": f"update {vid}",
        "key_outputs": outputs,
    }


def _owner_doc(*versions: tuple[str, float]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "current": versions[-1][0],
        "versions": [_owner_version(v, val) for v, val in versions],
    }


def _shared_input(
    version_no: int = 1, owner_value: float | None = 100, unit: str | None = "USD_bn"
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": "被投公司股权总价值",
        "cell": "Inputs!C8",
        "ref": {
            "workspace_id": WS_OWNER,
            "doc_key": "models",
            "version_no": version_no,
            "entry_id": "equity_value",
            "relation": "derived_from",
        },
        "owner_label": "QZX v01",
        "adopted": True,
    }
    if unit is not None:
        item["unit"] = unit
    if owner_value is not None:
        item["owner_value"] = owner_value
    return item


def _referencer_doc(shared_inputs: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "current": "v1",
        "versions": [
            {
                "id": "v1",
                "path": "model/WVR-model-v01.xlsx",
                "created_at": "2026-11-02T12:00:00Z",
                "reason": "initial",
                "shared_inputs": shared_inputs,
            }
        ],
    }


def _empty_agenda() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "as_of": "2026-11-01T12:00:00Z",
        "open_questions": [],
        "next_validations": [],
        "watch": {"events": []},
        "wake_conditions": [],
    }


# ---------------------------------------------------------------------------
# In-memory knowledge store: real apply_update for both the owner's models
# write and the linkage agenda writes, CAS on source="tool".
# ---------------------------------------------------------------------------


class _Store:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], list[dict[str, Any]]] = {}

    def seed(self, ws: str, doc_key: str, content: dict[str, Any]) -> None:
        self._append(ws, doc_key, content)

    def _append(self, ws: str, doc_key: str, content: dict[str, Any]) -> dict[str, Any]:
        rows = self.rows.setdefault((ws, doc_key), [])
        row = {
            "knowledge_version_id": f"kv-{ws[-2:]}-{doc_key}-{len(rows) + 1}",
            "workspace_id": ws,
            "doc_key": doc_key,
            "version_no": len(rows) + 1,
            "content": copy.deepcopy(content),
            "content_sha256": "x",
            "schema_valid": True,
            "files_written_at": None,
            "created_at": None,
        }
        rows.append(row)
        return row

    def latest(self, ws: str, doc_key: str) -> dict[str, Any] | None:
        rows = self.rows.get((ws, doc_key)) or []
        return rows[-1] if rows else None

    def questions(self, ws: str) -> list[dict[str, Any]]:
        row = self.latest(ws, "agenda")
        return (row or {}).get("content", {}).get("open_questions") or []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def fake_latest(ws: str, dk: str, **kwargs: Any) -> dict[str, Any] | None:
            return self.latest(ws, dk)

        async def fake_insert(**kw: Any) -> dict[str, Any]:
            cur = self.latest(kw["workspace_id"], kw["doc_key"])
            latest_no = cur["version_no"] if cur else None
            if kw.get("source") == "tool" and kw.get("base_version_no") != latest_no:
                raise db_knowledge.VersionConflict(kw["doc_key"], kw.get("base_version_no"), None)
            return self._append(kw["workspace_id"], kw["doc_key"], kw["content"])

        async def allow(ws: str, uid: str, **kwargs: Any) -> dict[str, Any]:
            return {"workspace_id": ws}

        async def fake_profile(w: Any, conn: Any = None, **kwargs: Any) -> str:
            return "company"

        monkeypatch.setattr(db_knowledge, "latest_version", fake_latest)
        monkeypatch.setattr(db_knowledge, "latest_valid_version", fake_latest)
        monkeypatch.setattr(
            db_knowledge, "insert_version",
            create_autospec(db_knowledge.insert_version, side_effect=fake_insert),
        )
        monkeypatch.setattr(
            db_knowledge, "list_all_latest_for_workspace",
            create_autospec(db_knowledge.list_all_latest_for_workspace, return_value={}),
        )
        monkeypatch.setattr(
            db_knowledge, "mark_files_written", create_autospec(db_knowledge.mark_files_written)
        )
        monkeypatch.setattr(svc_mod, "verify_workspace_access", allow)
        monkeypatch.setattr(svc_mod, "resolve_workspace_profile", fake_profile)
        monkeypatch.setattr(svc_mod, "is_coverage_units_enabled", lambda: True)
        import src.dalton.settings as settings_mod

        monkeypatch.setattr(settings_mod, "is_coverage_units_enabled", lambda: True)
        monkeypatch.setattr(
            cross_unit, "referencer_can_read_owner",
            create_autospec(_REAL["referencer_can_read_owner"], return_value=True),
        )


def _install_referers(
    monkeypatch: pytest.MonkeyPatch, store: _Store, referers: dict[str, dict[str, Any]]
) -> None:
    """Scan stand-in: run the real current-version matching on seeded referencer docs."""

    async def fake_find(*, workspace_id: str, entry_ids: set[str], before_version: int):
        out: dict[str, list[dict[str, Any]]] = {}
        for ws in referers:
            row = store.latest(ws, "models")
            cur = cross_unit._current_model_version((row or {}).get("content"))
            hits = [
                i for i in ((cur or {}).get("shared_inputs") or [])
                if i["ref"]["workspace_id"] == workspace_id
                and i["ref"]["entry_id"] in entry_ids
                and int(i["ref"]["version_no"]) < before_version
            ]
            if hits:
                out[ws] = hits
        return out

    for ws, doc in referers.items():
        store.seed(ws, "models", doc)
        store.seed(ws, "agenda", _empty_agenda())
    monkeypatch.setattr(
        cross_unit, "find_model_refs_to_owner",
        create_autospec(_REAL["find_model_refs_to_owner"], side_effect=fake_find),
    )


async def _publish(vid: str, value: float | None, base_version: int, **kw: Any) -> dict[str, Any]:
    """The owner's models registry write: append a version and point current at it."""
    return await svc_mod.apply_update(
        user_id=USER,
        workspace_id=WS_OWNER,
        doc_key="models",
        ops=[
            {"op": "append", "path": "/versions", "value": _owner_version(vid, value, **kw)},
            {"op": "set", "path": "/current", "value": vid},
        ],
        reason="publish new model version",
        base_version=base_version,
        source="tool",
        backend=None,
        skip_access_check=True,
    )


def _allow_write(monkeypatch: pytest.MonkeyPatch, **kw: Any) -> None:
    kw = kw or {"return_value": True}
    monkeypatch.setattr(
        cross_unit, "actor_can_write_workspace",
        create_autospec(_REAL["actor_can_write_workspace"], **kw),
    )




# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_changed_shared_outputs_needs_new_current_and_changed_entry() -> None:
    v1 = _owner_doc(("v1", 100))
    assert cross_unit.changed_shared_outputs(v1, _owner_doc(("v1", 100), ("v2", 120))) == {
        "equity_value": (
            _owner_version("v1", 100)["key_outputs"][0],
            _owner_version("v2", 120)["key_outputs"][0],
        )
    }
    # value unchanged
    assert cross_unit.changed_shared_outputs(v1, _owner_doc(("v1", 100), ("v2", 100))) == {}
    # current unchanged (a later version appended but current still v1)
    same_current = _owner_doc(("v1", 100), ("v2", 120))
    same_current["current"] = "v1"
    assert cross_unit.changed_shared_outputs(v1, same_current) == {}


def test_changed_shared_outputs_counts_unit_change_and_removed_entry() -> None:
    old = _owner_doc(("v1", 100))
    unit_changed = copy.deepcopy(old)
    unit_changed["versions"].append(_owner_version("v2", 100, unit="USD_mn"))
    unit_changed["current"] = "v2"
    assert set(cross_unit.changed_shared_outputs(old, unit_changed)) == {"equity_value"}

    # A removed entry counts even when it never had a value.
    old_no_value = {"schema_version": 1, "current": "v1", "versions": [_owner_version("v1", None)]}
    removed = copy.deepcopy(old_no_value)
    removed["versions"].append(_owner_version("v2", None, shared=False))
    removed["current"] = "v2"
    assert cross_unit.changed_shared_outputs(old_no_value, removed) == {
        "equity_value": (_owner_version("v1", None)["key_outputs"][0], None)
    }


def test_no_current_means_no_current_model() -> None:
    no_current = _owner_doc(("v1", 100), ("v2", 120))
    del no_current["current"]
    assert cross_unit._current_model_version(no_current) is None
    assert cross_unit.changed_shared_outputs(_owner_doc(("v1", 100)), no_current) == {}


def _make_scan_conn(
    rows: list[dict[str, Any]],
) -> tuple[Any, list[tuple[str, tuple[Any, ...]]]]:
    """Autospec'd ``psycopg.AsyncConnection`` + ``psycopg.AsyncCursor`` double."""
    import psycopg

    seen: list[tuple[str, tuple[Any, ...]]] = []
    cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    cursor.__aenter__.return_value = cursor
    cursor.__aexit__.return_value = None

    async def _execute(
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        seen.append((" ".join(str(query).split()), tuple(params or ())))
        return cursor

    async def _fetchall() -> list[dict[str, Any]]:
        needle = seen[-1][1][0]
        return [r for r in rows if needle in json.dumps(r["content"])]

    cursor.execute.side_effect = _execute
    cursor.fetchall.side_effect = _fetchall

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = None
    conn.cursor.return_value = cursor
    return conn, seen


@pytest.mark.asyncio
async def test_find_model_refs_checks_current_version_and_older_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.server.database.pool as pool_mod

    stale_history = _referencer_doc([])
    stale_history["versions"].insert(0, {**stale_history["versions"][0], "id": "v0",
                                          "shared_inputs": [_shared_input(version_no=1)]})
    no_current = _referencer_doc([_shared_input(version_no=1)])
    del no_current["current"]
    rows = [
        {"workspace_id": WS_REF_A, "version_no": 3, "content": _referencer_doc([_shared_input(version_no=1)])},
        # already on the new registry version: not stale
        {"workspace_id": WS_REF_B, "version_no": 2, "content": _referencer_doc([_shared_input(version_no=5)])},
        # only an old (non-current) model version references the owner
        {"workspace_id": "aaaaaaaa-0000-4000-8000-000000000004", "version_no": 2, "content": stale_history},
        # no current model at all
        {"workspace_id": "aaaaaaaa-0000-4000-8000-000000000005", "version_no": 1, "content": no_current},
        # the owner's own doc
        {"workspace_id": WS_OWNER, "version_no": 4, "content": _referencer_doc([_shared_input(version_no=1)])},
    ]
    conn, seen = _make_scan_conn(rows)
    monkeypatch.setattr(
        pool_mod, "get_db_connection", create_autospec(pool_mod.get_db_connection, return_value=conn)
    )
    out = await cross_unit.find_model_refs_to_owner(
        workspace_id=WS_OWNER, entry_ids={"equity_value"}, before_version=5
    )
    assert list(out) == [WS_REF_A]
    sql, params = seen[0]
    assert "doc_key = 'models'" in sql and "DISTINCT ON (workspace_id)" in sql
    assert params == (WS_OWNER,)


@pytest.mark.asyncio
async def test_actor_can_write_workspace_denial_vs_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    import src.dalton.auth as auth_mod

    async def _deny(ws: str, uid: str, **kwargs: Any) -> None:
        raise HTTPException(status_code=403, detail="Forbidden")

    async def _unavailable(ws: str, uid: str, **kwargs: Any) -> None:
        raise HTTPException(status_code=503, detail="unavailable")

    monkeypatch.setattr(auth_mod, "verify_workspace_access", _deny)
    assert await cross_unit.actor_can_write_workspace(USER, WS_REF_A) is False
    monkeypatch.setattr(auth_mod, "verify_workspace_access", _unavailable)
    with pytest.raises(HTTPException):
        await cross_unit.actor_can_write_workspace(USER, WS_REF_A)


@pytest.mark.asyncio
async def test_referencer_can_read_owner_uses_referencer_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.dalton.sharing as sharing_mod
    import src.server.database.workspace as ws_mod

    monkeypatch.setattr(
        ws_mod, "get_workspace",
        create_autospec(ws_mod.get_workspace, return_value={"workspace_id": WS_REF_A, "user_id": "user-2"}),
    )
    check = create_autospec(sharing_mod.require_workspace_access, return_value={})
    monkeypatch.setattr(sharing_mod, "require_workspace_access", check)
    assert await cross_unit.referencer_can_read_owner(WS_REF_A, WS_OWNER) is True
    assert check.call_args.args[:2] == (WS_OWNER, "user-2")
    assert check.call_args.kwargs["need"] == "read"

    from fastapi import HTTPException

    check.side_effect = HTTPException(status_code=404, detail="hidden")
    assert await cross_unit.referencer_can_read_owner(WS_REF_A, WS_OWNER) is False


# ---------------------------------------------------------------------------
# Acceptance cases (design §8 row 6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_version_with_changed_value_writes_one_item_per_referencer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {
        WS_REF_A: _referencer_doc([_shared_input()]),
        WS_REF_B: _referencer_doc([_shared_input(owner_value=None)]),
    })
    _allow_write(monkeypatch)

    res = await _publish("v2", 120, base_version=1)
    assert res["ok"] is True, res
    assert [e["status"] for e in res["cross_unit_effects"]] == ["created", "created"]
    for ws in (WS_REF_A, WS_REF_B):
        qs = store.questions(ws)
        assert len(qs) == 1
        q = qs[0]
        assert q["origin"] == "model"
        assert q["question"] == (
            "【模型】共用假设待复核：QZX 被投公司股权总价值 已更新到 v2，"
            "取值由 100 USD_bn 到 120 USD_bn；本模型仍引用 QZX v01"
        )
        assert cross_unit.source_ref_key(q["source_ref"]) == (
            WS_OWNER, "models", "2", "equity_value", "derived_from"
        )

    # The same event again (e.g. a director retry or a second linkage run) dedups.
    again = await cross_unit.propagate_model_change(
        user_id=USER,
        workspace_id=WS_OWNER,
        old_doc=_owner_doc(("v1", 100)),
        new_doc=_owner_doc(("v1", 100), ("v2", 120)),
        new_version_no=2,
    )
    assert [e["status"] for e in again] == ["skipped_duplicate", "skipped_duplicate"]
    assert len(store.questions(WS_REF_A)) == 1
    assert len(store.questions(WS_REF_B)) == 1


@pytest.mark.asyncio
async def test_unreadable_owner_gets_reminder_without_values(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    store.install(monkeypatch)
    monkeypatch.setattr(
        cross_unit, "referencer_can_read_owner",
        create_autospec(_REAL["referencer_can_read_owner"], return_value=False),
    )
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input()])})
    _allow_write(monkeypatch)

    res = await _publish("v2", 120, base_version=1)
    assert res["ok"] is True
    [q] = store.questions(WS_REF_A)
    assert q["question"] == (
        "【模型】共用假设待复核：QZX 被投公司股权总价值 已更新到 v2；本模型仍引用 QZX v01"
    )
    assert "100" not in q["question"] and "120" not in q["question"]


@pytest.mark.asyncio
async def test_unchanged_value_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input()])})

    res = await _publish("v2", 100, base_version=1)
    assert res["ok"] is True
    assert "cross_unit_effects" not in res
    assert store.questions(WS_REF_A) == []
    cross_unit.find_model_refs_to_owner.assert_not_called()


@pytest.mark.asyncio
async def test_unit_change_is_delivered_with_each_side_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input(owner_value=None)])})
    _allow_write(monkeypatch)

    res = await _publish("v2", 100000, base_version=1, unit="USD_mn")
    assert res["ok"] is True
    [q] = store.questions(WS_REF_A)
    assert "取值由 100 USD_bn 到 100000 USD_mn" in q["question"]


@pytest.mark.asyncio
async def test_removed_entry_without_value_is_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", {"schema_version": 1, "current": "v1",
                                    "versions": [_owner_version("v1", None)]})
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input(owner_value=None)])})
    _allow_write(monkeypatch)

    res = await _publish("v2", None, base_version=1, shared=False)
    assert res["ok"] is True
    [q] = store.questions(WS_REF_A)
    assert "取值由 （无） 到 （无）" in q["question"]


@pytest.mark.asyncio
async def test_value_back_to_original_still_reaches_referencer_on_old_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """100 -> 120 -> 100: a referencer still anchored at registry v1 is reminded each time."""
    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input(owner_value=100)])})
    _allow_write(monkeypatch)

    assert (await _publish("v2", 120, base_version=1))["ok"] is True
    assert (await _publish("v3", 100, base_version=2))["ok"] is True
    qs = store.questions(WS_REF_A)
    assert [q["source_ref"]["version_no"] for q in qs] == [2, 3]
    assert "已更新到 v3" in qs[1]["question"]


@pytest.mark.asyncio
async def test_no_write_access_is_skipped_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input()])})
    _allow_write(monkeypatch, return_value=False)

    with caplog.at_level("INFO", logger=cross_unit.logger.name):
        res = await _publish("v2", 120, base_version=1)
    assert res["ok"] is True
    assert [e["status"] for e in res["cross_unit_effects"]] == ["skipped_no_access"]
    assert store.questions(WS_REF_A) == []
    assert any("skipped" in r.getMessage() and WS_REF_A in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_failed_target_is_recorded_as_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input()])})
    _allow_write(monkeypatch, side_effect=[True, RuntimeError("boom")])
    persist = create_autospec(_REAL["persist_failed_linkage"], return_value=True)
    monkeypatch.setattr(cross_unit, "persist_failed_linkage", persist)

    res = await _publish("v2", 120, base_version=1)
    assert res["ok"] is True
    assert [e["status"] for e in res["cross_unit_effects"]] == ["failed"]
    effect = persist.call_args.args[1]
    assert effect["origin"] == "model"
    assert effect["target_workspace_id"] == WS_REF_A
    assert effect["source_ref"]["doc_key"] == "models"
    assert "已记为 gap" in res["message"]


@pytest.mark.asyncio
async def test_permission_lookup_failure_is_a_gap_not_no_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    import src.dalton.auth as auth_mod

    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input()])})

    async def _unavailable(ws: str, uid: str, **kwargs: Any) -> None:
        raise HTTPException(status_code=503, detail="Workspace access verification unavailable")

    monkeypatch.setattr(auth_mod, "verify_workspace_access", _unavailable)
    persist = create_autospec(_REAL["persist_failed_linkage"], return_value=True)
    monkeypatch.setattr(cross_unit, "persist_failed_linkage", persist)

    res = await _publish("v2", 120, base_version=1)
    assert res["ok"] is True
    assert [e["status"] for e in res["cross_unit_effects"]] == ["failed"]
    assert persist.call_args.args[1]["target_workspace_id"] == WS_REF_A
    assert store.questions(WS_REF_A) == []


@pytest.mark.asyncio
async def test_scan_failure_keeps_owner_write_and_records_replayable_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.dalton.database.cross_unit_requests as cur_db

    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    monkeypatch.setattr(
        cross_unit, "find_model_refs_to_owner",
        create_autospec(_REAL["find_model_refs_to_owner"], side_effect=RuntimeError("scan down")),
    )
    insert = create_autospec(cur_db.insert_request, return_value={"request_id": "r1"})
    monkeypatch.setattr(cur_db, "insert_request", insert)

    res = await _publish("v2", 120, base_version=1)
    assert res["ok"] is True
    assert res["version_no"] == 2
    assert store.latest(WS_OWNER, "models")["content"]["current"] == "v2"
    assert [e["kind"] for e in res["cross_unit_effects"]] == ["model_scan"]
    assert "已记为 gap" in res["message"]
    kw = insert.call_args.kwargs
    assert kw["kind"] == "linkage_retry"
    assert kw["target_workspace_id"] == WS_OWNER
    assert kw["payload"]["effect_kind"] == "model_scan"
    assert kw["payload"]["source_ref"] == {"workspace_id": WS_OWNER, "doc_key": "models", "version_no": 2}


@pytest.mark.asyncio
async def test_retry_replays_model_scan_gap_from_stored_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.dalton.database.cross_unit_requests as cur_db

    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100), ("v2", 120)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input()])})
    _allow_write(monkeypatch)

    async def fake_get_version(ws: str, dk: str, no: int) -> dict[str, Any] | None:
        return next((r for r in store.rows.get((ws, dk), []) if r["version_no"] == no), None)

    async def fake_list_versions(ws: str, dk: str, limit: int = 50, before: int | None = None):
        rows = [r for r in store.rows.get((ws, dk), []) if before is None or r["version_no"] < before]
        return list(reversed(rows))

    monkeypatch.setattr(db_knowledge, "get_version", create_autospec(db_knowledge.get_version, side_effect=fake_get_version))
    monkeypatch.setattr(db_knowledge, "list_versions", create_autospec(db_knowledge.list_versions, side_effect=fake_list_versions))
    gap_row = {
        "request_id": "r1",
        "target_workspace_id": WS_OWNER,
        "question": "【模型】共用假设联动待补发",
        "payload": {
            "origin": "model",
            "effect_kind": "model_scan",
            "source_ref": {"workspace_id": WS_OWNER, "doc_key": "models", "version_no": 2},
        },
        "created_at": "2026-12-01T00:00:00+00:00",
    }
    monkeypatch.setattr(
        cur_db, "list_linkage_retry_batch",
        create_autospec(cur_db.list_linkage_retry_batch, side_effect=[([gap_row], 1), ([], 0)]),
    )
    update = create_autospec(cur_db.update_request, return_value={})
    monkeypatch.setattr(cur_db, "update_request", update)

    out = await cross_unit.retry_linkage_rows(USER)
    assert out["results"][0]["status"] == "replayed"
    [q] = store.questions(WS_REF_A)
    assert "取值由 100 USD_bn 到 120 USD_bn" in q["question"]
    assert q["source_ref"]["version_no"] == 2
    assert update.call_args.kwargs["status"] == "fulfilled"


@pytest.mark.asyncio
async def test_direct_edit_of_models_runs_model_linkage(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    import src.dalton.knowledge.reconcile as rec
    from src.dalton.database import publications as db_publications
    from src.dalton.knowledge.service import canonical_json

    async def fake_profile(ws: Any, conn: Any = None, **kwargs: Any) -> str:
        return "company"

    monkeypatch.setattr(rec, "resolve_workspace_profile", fake_profile)
    monkeypatch.setattr(rec, "is_coverage_units_enabled", lambda: True)

    old_doc = _owner_doc(("v1", 100))
    _, old_sha = canonical_json(old_doc)
    edited_doc = _owner_doc(("v1", 100), ("v2", 120))
    edited_text, _ = canonical_json(edited_doc)
    store: dict[str, list[dict[str, Any]]] = {
        "models": [{
            "knowledge_version_id": "kv-m1", "workspace_id": WS_OWNER, "doc_key": "models",
            "version_no": 1, "content": old_doc, "content_sha256": old_sha, "source": "tool",
            "schema_valid": True, "files_written_at": "2026-11-01T11:00:00+00:00",
            "created_at": "2026-11-01T11:00:00+00:00",
        }]
    }

    async def fake_latest(ws: str, dk: str, **kwargs: Any) -> dict[str, Any] | None:
        rows = store.get(dk, [])
        return rows[-1] if rows else None

    async def fake_list_all(ws: str, valid_only: bool = False) -> dict[str, Any]:
        return {dk: rows[-1] for dk, rows in store.items() if rows}

    async def fake_insert(**kw: Any) -> dict[str, Any]:
        rows = store.setdefault(kw["doc_key"], [])
        row = {
            "knowledge_version_id": f"kv-{kw['doc_key']}-{len(rows) + 1}",
            "workspace_id": kw["workspace_id"], "doc_key": kw["doc_key"],
            "version_no": len(rows) + 1, "content": copy.deepcopy(kw["content"]),
            "content_sha256": kw["content_sha256"], "source": kw.get("source"),
            "schema_valid": kw.get("schema_valid", True), "files_written_at": None, "created_at": None,
        }
        rows.append(row)
        return row

    monkeypatch.setattr(db_knowledge, "latest_version", fake_latest)
    monkeypatch.setattr(db_knowledge, "latest_valid_version", fake_latest)
    monkeypatch.setattr(db_knowledge, "list_all_latest_for_workspace", fake_list_all)
    monkeypatch.setattr(db_knowledge, "insert_version", fake_insert)
    monkeypatch.setattr(db_knowledge, "mark_files_written", create_autospec(db_knowledge.mark_files_written))
    monkeypatch.setattr(
        db_knowledge, "latest_written_valid_version",
        create_autospec(db_knowledge.latest_written_valid_version, return_value=None),
    )
    monkeypatch.setattr(
        db_publications, "list_publication_files",
        create_autospec(db_publications.list_publication_files, return_value=[]),
    )

    async def fake_meta(ws: str) -> dict[str, Any]:
        return {"data/models.json": {
            "kind": "file", "content_hash": hashlib.sha256(edited_text.encode("utf-8")).hexdigest(),
        }}

    async def fake_get_file(ws: str, path: str, include_content: bool = False) -> dict[str, Any]:
        return {"path": path}

    async def fake_resolve_text(file_row: Any, *, user_id: str, context: str) -> str | None:
        return edited_text if file_row and file_row["path"] == "data/models.json" else None

    monkeypatch.setattr(rec, "get_file_metadata_for_sync", fake_meta)
    monkeypatch.setattr(rec, "db_get_file", fake_get_file)
    monkeypatch.setattr(rec, "resolve_file_text_or_none", fake_resolve_text)

    failed = {"kind": "model_scan", "status": "failed", "error": "scan down", "origin": "model",
              "target_workspace_id": WS_OWNER, "question": "q",
              "source_ref": {"workspace_id": WS_OWNER, "doc_key": "models", "version_no": 2}}
    calls: list[dict[str, Any]] = []

    async def _spy_propagate(**kwargs: Any) -> list[dict[str, Any]]:
        calls.append(kwargs)
        return [failed]

    monkeypatch.setattr(cross_unit, "propagate_model_change", _spy_propagate)
    persist = create_autospec(_REAL["persist_failed_linkage"], return_value=True)
    monkeypatch.setattr(cross_unit, "persist_failed_linkage", persist)

    result = await rec.detect_direct_edits(WS_OWNER, USER, storage_owner_id=USER, skip_access_check=True)
    assert result["recorded_versions"], "the direct edit is recorded as a version"
    [kw] = calls
    assert kw["old_doc"]["current"] == "v1"
    assert kw["new_doc"]["current"] == "v2"
    assert kw["new_version_no"] == 2
    assert persist.call_args.args == (USER, failed)


@pytest.mark.asyncio
async def test_old_value_never_borrows_another_versions_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Anchored at v1 with a stored 100 (no stored unit); v2 switches to USD_mn; v3 follows."""
    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(
        monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input(owner_value=100, unit=None)])}
    )
    _allow_write(monkeypatch)

    assert (await _publish("v2", 100000, base_version=1, unit="USD_mn"))["ok"] is True
    assert (await _publish("v3", 120000, base_version=2, unit="USD_mn"))["ok"] is True
    qs = [q["question"] for q in store.questions(WS_REF_A)]
    assert len(qs) == 2
    assert all("由 100 USD_mn" not in q for q in qs)
    assert "取值由 100 到 120000 USD_mn" in qs[1]


@pytest.mark.asyncio
async def test_owner_tier_lookup_failure_is_a_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    import src.dalton.auth as auth_mod
    from src.dalton.sharing import OwnerTierUnavailable

    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input()])})

    async def _tier_unavailable(ws: str, uid: str, **kwargs: Any) -> None:
        raise OwnerTierUnavailable()

    monkeypatch.setattr(auth_mod, "verify_workspace_access", _tier_unavailable)
    persist = create_autospec(_REAL["persist_failed_linkage"], return_value=True)
    monkeypatch.setattr(cross_unit, "persist_failed_linkage", persist)

    res = await _publish("v2", 120, base_version=1)
    assert res["ok"] is True
    assert [e["status"] for e in res["cross_unit_effects"]] == ["failed"]
    assert persist.call_args.args[1]["target_workspace_id"] == WS_REF_A
    assert store.questions(WS_REF_A) == []


@pytest.mark.asyncio
async def test_replay_after_sharing_revoked_delivers_valueless_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.dalton.database.cross_unit_requests as cur_db

    store = _Store()
    store.install(monkeypatch)
    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    _install_referers(monkeypatch, store, {WS_REF_A: _referencer_doc([_shared_input()])})
    # First delivery attempt: readable, but the agenda write fails -> gap.
    _allow_write(monkeypatch, side_effect=[True, RuntimeError("boom")])
    insert = create_autospec(cur_db.insert_request, return_value={"request_id": "r1"})
    monkeypatch.setattr(cur_db, "insert_request", insert)

    res = await _publish("v2", 120, base_version=1)
    assert [e["status"] for e in res["cross_unit_effects"]] == ["failed"]
    gap = insert.call_args.kwargs
    assert "取值由 100 USD_bn 到 120 USD_bn" in gap["question"]

    # Sharing is revoked before the patrol replays the gap.
    monkeypatch.setattr(
        cross_unit, "referencer_can_read_owner",
        create_autospec(_REAL["referencer_can_read_owner"], return_value=False),
    )
    _allow_write(monkeypatch)
    gap_row = {
        "request_id": "r1",
        "target_workspace_id": gap["target_workspace_id"],
        "question": gap["question"],
        "payload": gap["payload"],
        "created_at": "2026-12-01T00:00:00+00:00",
    }
    monkeypatch.setattr(
        cur_db, "list_linkage_retry_batch",
        create_autospec(cur_db.list_linkage_retry_batch, side_effect=[([gap_row], 1), ([], 0)]),
    )
    monkeypatch.setattr(cur_db, "update_request", create_autospec(cur_db.update_request, return_value={}))

    out = await cross_unit.retry_linkage_rows(USER)
    assert out["results"][0]["status"] == "created"
    [q] = store.questions(WS_REF_A)
    assert q["question"] == (
        "【模型】共用假设待复核：QZX 被投公司股权总价值 已更新到 v2；本模型仍引用 QZX v01"
    )


@pytest.mark.asyncio
async def test_topic_workspace_without_ticker_receives_model_re_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A topic/sector reconciliation workspace (no stock ticker) still gets the re-review.

    Provides the topic workspace's models row at the DB boundary so both the real
    ``find_model_refs_to_owner`` scan and the real agenda write execute end to end.
    """
    import src.dalton.knowledge.profiles as profiles_mod
    import src.server.database.pool as pool_mod

    ws_topic = "aaaaaaaa-0000-4000-8000-000000000099"
    store = _Store()
    store.install(monkeypatch)

    async def _profile_side_effect(workspace_id: str, *, conn: Any = None) -> str:
        return profiles_mod.PROFILE_SECTOR if str(workspace_id) == ws_topic else "company"

    profile_mock = create_autospec(
        profiles_mod.resolve_workspace_profile, side_effect=_profile_side_effect
    )
    monkeypatch.setattr(svc_mod, "resolve_workspace_profile", profile_mock)

    store.seed(WS_OWNER, "models", _owner_doc(("v1", 100)))
    topic_input = {
        **_shared_input(),
        "own_value": 100.0,
        "pair_id": "supply_demand_fy2027",
        "side": "a",
    }
    topic_models_doc = {
        "schema_version": 1,
        "current": "v1",
        "versions": [
            {
                "id": "v1",
                "path": "model/topic-recon-v01.xlsx",
                "created_at": "2026-11-02T12:00:00Z",
                "reason": "initial topic reconciliation",
                "shared_inputs": [topic_input],
            }
        ],
    }
    store.seed(ws_topic, "models", topic_models_doc)
    store.seed(ws_topic, "agenda", _empty_agenda())

    conn, seen = _make_scan_conn(
        [
            {"workspace_id": WS_OWNER, "version_no": 2, "content": _owner_doc(("v1", 100), ("v2", 125))},
            {"workspace_id": ws_topic, "version_no": 1, "content": topic_models_doc},
        ]
    )
    monkeypatch.setattr(
        pool_mod, "get_db_connection", create_autospec(pool_mod.get_db_connection, return_value=conn)
    )
    _allow_write(monkeypatch)

    res = await _publish("v2", 125, base_version=1)
    assert res["ok"] is True, res
    assert seen and "doc_key = 'models'" in seen[0][0]
    assert any(call.args[0] == ws_topic for call in profile_mock.call_args_list)
    assert [e["status"] for e in res["cross_unit_effects"]] == ["created"]
    qs = store.questions(ws_topic)
    assert len(qs) == 1
    assert qs[0]["origin"] == "model"
    assert qs[0]["question"] == (
        "【模型】共用假设待复核：QZX 被投公司股权总价值 已更新到 v2，"
        "取值由 100 USD_bn 到 125 USD_bn；本模型仍引用 QZX v01"
    )
    assert cross_unit.source_ref_key(qs[0]["source_ref"]) == (
        WS_OWNER, "models", "2", "equity_value", "derived_from"
    )
