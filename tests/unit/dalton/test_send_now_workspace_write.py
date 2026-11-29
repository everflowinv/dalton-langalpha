"""Unit tests for current workspace write permission checks on send-now routes (sync15a r2 #5)."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.server.app.threads import messaging, tasks
from src.server.database import conversation as conversation_db
from src.server.services.report_back import task_steer as task_steer_mod
from src.server.services.runs import admission as admission_mod
from src.server.services.shared_workspaces import access as access_mod


def _colleague_thread_meta(
    *, thread_owner: str = "alice", workspace_owner: str = "bob", workspace_id: str = "ws-bob"
) -> dict[str, str]:
    return {
        "user_id": thread_owner,
        "workspace_owner_id": workspace_owner,
        "workspace_id": workspace_id,
    }


@pytest.mark.asyncio
async def test_send_steer_now_blocks_colleague_after_downgrade_to_readonly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member queues a steer while holding write permission, then workspace access is
    downgraded to read-only: send-now must reject with 403 before updating the queued steer."""
    meta = _colleague_thread_meta(thread_owner="alice", workspace_owner="bob")
    can_write = {"value": True}

    async def _fake_get_meta(thread_id: str, conn=None):
        assert thread_id == "t-1"
        return meta

    async def _fake_require_ws(
        workspace_id, user_id, channel="web", need="read", *, workspace=None, conn=None
    ):
        assert workspace_id == "ws-bob"
        assert user_id == "alice"
        assert channel == "web"
        assert need == "write"
        if not can_write["value"]:
            raise HTTPException(status_code=403, detail="Workspace access is read-only")
        return {"workspace_id": "ws-bob", "user_id": "bob"}

    async def _fake_mark_send_now(thread_id: str, request_key: str, user_id: str) -> bool:
        return True

    get_meta_mock = create_autospec(conversation_db.get_thread_auth_meta, side_effect=_fake_get_meta)
    req_ws_mock = create_autospec(dalton_sharing.require_workspace_access, side_effect=_fake_require_ws)
    mark_mock = create_autospec(admission_mod.send_steer_now, side_effect=_fake_mark_send_now)

    monkeypatch.setattr(messaging, "get_thread_auth_meta", get_meta_mock)
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=False),
    )
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_mock)
    monkeypatch.setattr(admission_mod, "send_steer_now", mark_mock)

    # While Alice has write access: succeeds and forwards sender user_id ("alice").
    res = await messaging.send_steer_now("t-1", "req-1", "alice")
    assert res == {"sent_now": True}
    mark_mock.assert_awaited_once_with("t-1", "req-1", "alice")

    # After Bob downgrades Alice to read-only: blocked with 403 before updating steer.
    mark_mock.reset_mock()
    can_write["value"] = False
    with pytest.raises(HTTPException) as exc_info:
        await messaging.send_steer_now("t-1", "req-1", "alice")
    assert exc_info.value.status_code == 403
    mark_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_subagent_message_now_blocks_colleague_after_downgrade_to_readonly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member queues a subagent message while holding write permission, then workspace access is
    downgraded to read-only: task send-now must reject with 403 before updating the queued message."""
    meta = _colleague_thread_meta(thread_owner="alice", workspace_owner="bob")
    can_write = {"value": True}

    async def _fake_get_meta(thread_id: str, conn=None):
        assert thread_id == "t-2"
        return meta

    async def _fake_require_ws(
        workspace_id, user_id, channel="web", need="read", *, workspace=None, conn=None
    ):
        assert workspace_id == "ws-bob"
        assert user_id == "alice"
        assert channel == "web"
        assert need == "write"
        if not can_write["value"]:
            raise HTTPException(status_code=403, detail="Workspace access is read-only")
        return {"workspace_id": "ws-bob", "user_id": "bob"}

    async def _fake_send_task_now(
        thread_id: str, task_id: str, input_id: str, user_id: str
    ) -> bool:
        return True

    get_meta_mock = create_autospec(conversation_db.get_thread_auth_meta, side_effect=_fake_get_meta)
    req_ws_mock = create_autospec(dalton_sharing.require_workspace_access, side_effect=_fake_require_ws)
    send_task_mock = create_autospec(
        task_steer_mod.send_task_message_now, side_effect=_fake_send_task_now
    )

    monkeypatch.setattr(conversation_db, "get_thread_auth_meta", get_meta_mock)
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=False),
    )
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_mock)
    monkeypatch.setattr(task_steer_mod, "send_task_message_now", send_task_mock)

    # While Alice has write access: succeeds and forwards sender user_id ("alice").
    res = await tasks.send_subagent_message_now("t-2", "task-1", "inp-1", "alice")
    assert res == {"sent_now": True}
    send_task_mock.assert_awaited_once_with("t-2", "task-1", "inp-1", "alice")

    # After Bob downgrades Alice to read-only: blocked with 403 before updating queued task message.
    send_task_mock.reset_mock()
    can_write["value"] = False
    with pytest.raises(HTTPException) as exc_info:
        await tasks.send_subagent_message_now("t-2", "task-1", "inp-1", "alice")
    assert exc_info.value.status_code == 403
    send_task_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_steer_now_on_foreign_owned_thread_blocks_after_downgrade_to_readonly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Member queues a steer into a colleague-owned thread while holding write access,
    then loses write access: foreign-thread authorization rejects with 403."""
    meta = _colleague_thread_meta(thread_owner="bob", workspace_owner="bob")
    can_write = {"value": True}

    async def _fake_get_meta(thread_id: str, conn=None):
        return meta

    async def _fake_require_thread_access(
        thread_id,
        user_id,
        channel="web",
        need="read",
        *,
        owner_id=None,
        workspace_owner_id=None,
        workspace_id=None,
        conn=None,
    ):
        assert thread_id == "t-bob"
        assert user_id == "alice"
        assert need == "write"
        if not can_write["value"]:
            raise HTTPException(status_code=403, detail="Workspace access is read-only")
        return {"workspace_id": "ws-bob", "user_id": "bob"}

    async def _fake_mark_send_now(thread_id: str, request_key: str, user_id: str) -> bool:
        return True

    get_meta_mock = create_autospec(conversation_db.get_thread_auth_meta, side_effect=_fake_get_meta)
    req_thread_mock = create_autospec(
        dalton_sharing.require_thread_access, side_effect=_fake_require_thread_access
    )
    mark_mock = create_autospec(admission_mod.send_steer_now, side_effect=_fake_mark_send_now)

    monkeypatch.setattr(messaging, "get_thread_auth_meta", get_meta_mock)
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=True),
    )
    monkeypatch.setattr(dalton_sharing, "require_thread_access", req_thread_mock)
    monkeypatch.setattr(admission_mod, "send_steer_now", mark_mock)
    monkeypatch.setattr(
        access_mod,
        "thread_access",
        create_autospec(access_mod.thread_access),
    )

    res = await messaging.send_steer_now("t-bob", "req-2", "alice")
    assert res == {"sent_now": True}
    mark_mock.assert_awaited_once_with("t-bob", "req-2", "alice")

    mark_mock.reset_mock()
    can_write["value"] = False
    with pytest.raises(HTTPException) as exc_info:
        await messaging.send_steer_now("t-bob", "req-2", "alice")
    assert exc_info.value.status_code == 403
    mark_mock.assert_not_awaited()
