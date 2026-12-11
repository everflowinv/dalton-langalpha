"""A token-sent steer promoted into its own turn keeps ``turn_sender_token``.

When a PAT, OAuth client, or CLI computer token sends a steering message while a
turn is running and that steer is later promoted to a standalone turn via
``execute_steer``, the internal service POST must keep the original token kind so
the promoted turn is still classified as a token turn (no account-defaults
confirmation card). A web user's promoted steer stays a user-started turn, and
no non-service client may forge ``turn_sender_token``.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import pytest
from starlette.requests import Request

import src.server.app.users as users_app
import src.server.database.user as user_db
from src.dalton import maintenance_gate
from src.dalton.llm.thread_model_dalton import (
    refuse_shared_workspace_thread,
    resolve_retried_turn_origin,
)
from src.dalton.services import purge_fence
from src.dalton.tools import thread_model_tools as tool_mod
from src.dalton.tools.thread_model_tools import create_thread_model_tools
from src.dalton.turn_origin import (
    TURN_SENDER_TOKEN_KEY,
    apply_turn_sender_token,
    is_user_started_turn,
)
from src.llms.llm import ModelConfig
from src.server.app.threads import messaging
from src.server.database.runs import lifecycle as tl_db
from src.server.database.runs import notification_parking as parking_db
from src.server.database.runs import outbox as outbox_db
from src.server.database.runs import steers as steers_db
from src.server.dependencies import cli_approval, usage_limits
from src.server.dependencies.principal import Principal
from src.server.dependencies.usage_limits import ChatAuthResult
from src.server.handlers.chat import admission_gate, agent_run
from src.server.handlers.chat.request_prep import build_graph_config
from src.server.handlers.chat.steering import steer_payload
from src.server.models.chat import ChatRequest
from src.server.services.report_back import notify_turn, steer_executor
from src.server.services.runs.executor import LocalRunExecutor
from src.server.services.shared_workspaces.turn import TurnIdentity
from src.server.services.thread_mutation import ThreadMutationRunner
from src.server.services.turn_runtime import TurnRoute
from src.server.services.workspace_manager import WorkspaceManager
from src.tools.secretary._commands import hitl_confirm as real_hitl_confirm

THREAD_ID = "b2200000-0000-4000-8000-000000000525"
WORKSPACE_ID = "c3300000-0000-4000-8000-000000000525"
USER_ID = "usr-steer-525"
JOB_ID = "job-steer-525"

CATALOG = {
    "model-a": {"display_name": "Model A", "visible": True, "provider": "p"},
    "model-b": {"display_name": "Model B", "visible": True, "provider": "p"},
}
PREFS_ROW = {
    "model_preference": {"preferred_model": "model-a", "reasoning_effort": "low"},
    "other_preference": {},
}


def _say(**fields: Any) -> ChatRequest:
    return ChatRequest(
        workspace_id=WORKSPACE_ID,
        messages=[{"role": "user", "content": "change default model to model-b"}],
        platform="web",
        **fields,
    )


def _raw_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/v1/threads/{THREAD_ID}/messages",
            "headers": raw_headers,
            "query_string": b"",
        }
    )


def _catalog() -> ModelConfig:
    mc = create_autospec(ModelConfig, instance=True)
    mc.llm_config = CATALOG
    mc.get_model_config.side_effect = CATALOG.get
    mc.get_provider_info.return_value = {}
    mc.listed_models.return_value = list(CATALOG.items())
    return mc


async def _admit_with_principal(
    principal: Principal,
    body: ChatRequest,
    *,
    is_service: bool,
) -> messaging.AdmittedTurn:
    raw = _raw_request()
    auth = ChatAuthResult(user_id=principal.user_id, is_byok=False)

    async def _limit(user_id: str) -> ChatAuthResult:
        return auth

    limit = create_autospec(_limit, return_value=auth)
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                messaging,
                "_is_service_request",
                create_autospec(messaging._is_service_request, return_value=is_service),
            )
        )
        stack.enter_context(
            patch.object(
                maintenance_gate,
                "enforce_maintenance_admission_for_thread",
                create_autospec(
                    maintenance_gate.enforce_maintenance_admission_for_thread,
                    return_value=None,
                ),
            )
        )
        stack.enter_context(
            patch.object(
                purge_fence,
                "check_thread_not_purging_fast",
                create_autospec(purge_fence.check_thread_not_purging_fast, return_value=None),
            )
        )
        stack.enter_context(
            patch.object(
                cli_approval,
                "admit_turn",
                create_autospec(cli_approval.admit_turn, return_value=None),
            )
        )
        return await messaging._admit(
            principal, raw, body, THREAD_ID, limit, from_path=True
        )


async def _invoke_set_account_default(
    config: dict[str, Any], *, confirm: Any
) -> tuple[str, Any]:
    tool = create_thread_model_tools()[0]
    write = create_autospec(
        users_app.update_preferences,
        return_value=SimpleNamespace(threads_reassigned=0),
    )
    refuse = create_autospec(refuse_shared_workspace_thread, return_value=None)
    with (
        patch.object(
            tool_mod.LLMFactory,
            "get_model_config",
            create_autospec(
                tool_mod.LLMFactory.get_model_config, return_value=_catalog()
            ),
        ),
        patch(
            f"{tool_mod.__name__}._is_runtime_enabled",
            create_autospec(tool_mod._is_runtime_enabled, return_value=True),
        ),
        patch.object(
            user_db,
            "get_user_preferences",
            create_autospec(user_db.get_user_preferences, return_value=PREFS_ROW),
        ),
        patch.object(tool_mod, "hitl_confirm", confirm),
        patch.object(users_app, "update_preferences", write),
        patch.object(tool_mod, "refuse_shared_workspace_thread", refuse),
    ):
        message = await tool.ainvoke(
            {
                "name": "switch_thread_model",
                "args": {"action": "set_account_default", "model": "model-b"},
                "id": "call-525",
                "type": "tool_call",
            },
            config=config,
        )
    return message.content, write


def test_client_supplied_turn_sender_token_is_stripped_on_non_service_request() -> None:
    raw = _raw_request()
    with patch.object(
        messaging,
        "_is_service_request",
        create_autospec(messaging._is_service_request, return_value=False),
    ):
        cleared = messaging._client_body(_say(turn_sender_token="pat"), raw)

    assert cleared.turn_sender_token is None


def test_service_request_preserves_server_stamped_turn_sender_token() -> None:
    raw = _raw_request()
    with patch.object(
        messaging,
        "_is_service_request",
        create_autospec(messaging._is_service_request, return_value=True),
    ):
        preserved = messaging._client_body(_say(turn_sender_token="oauth"), raw)

    assert preserved.turn_sender_token == "oauth"


def test_steer_payload_carries_turn_sender_token_only_when_set() -> None:
    with_token = steer_payload("also bonds", USER_ID, turn_sender_token="pat")
    without_token = steer_payload("also bonds", USER_ID)

    assert with_token[TURN_SENDER_TOKEN_KEY] == "pat"
    assert TURN_SENDER_TOKEN_KEY not in without_token


@pytest.mark.asyncio
async def test_agent_run_forwards_turn_sender_token_to_wait_or_steer() -> None:
    manager = create_autospec(LocalRunExecutor, instance=True)
    manager.get_admission_lock.return_value = asyncio.Lock()
    manager.cancel_stale_workflow.return_value = None

    wm = create_autospec(WorkspaceManager, instance=True)
    wm.has_ready_session.return_value = True

    mutation_runner = create_autospec(ThreadMutationRunner, instance=True)
    mutation_runner.holding_verb.return_value = None

    wos = create_autospec(agent_run.wait_or_steer, return_value=(False, None))
    release = create_autospec(usage_limits.release_burst_slot, return_value=None)

    with ExitStack() as stack:
        stack.enter_context(patch.object(agent_run.runtime, "agent_config", object()))
        stack.enter_context(patch.object(agent_run, "wait_or_steer", wos))
        stack.enter_context(patch.object(usage_limits, "release_burst_slot", release))
        stack.enter_context(
            patch.object(
                LocalRunExecutor,
                "get_instance",
                create_autospec(LocalRunExecutor.get_instance, return_value=manager),
            )
        )
        stack.enter_context(
            patch.object(
                WorkspaceManager,
                "get_instance",
                create_autospec(WorkspaceManager.get_instance, return_value=wm),
            )
        )
        stack.enter_context(
            patch.object(
                ThreadMutationRunner,
                "get_instance",
                create_autospec(ThreadMutationRunner.get_instance, return_value=mutation_runner),
            )
        )
        gen = agent_run.astream_agent_workflow(
            request=_say(turn_sender_token="pat"),
            thread_id=THREAD_ID,
            run_id="run-525",
            user_input="change default model to model-b",
            user_id=USER_ID,
            route=TurnRoute(WORKSPACE_ID, "analyst", USER_ID),
            identity=TurnIdentity(USER_ID, USER_ID, USER_ID),
        )
        async for _ in gen:
            pass

    wos.assert_awaited_once()
    assert wos.await_args.kwargs["turn_sender_token"] == "pat"


@pytest.mark.asyncio
@pytest.mark.parametrize("token_auth", ["pat", "oauth", "computer"])
async def test_token_steer_promoted_to_turn_stays_token_turn_with_no_card(
    token_auth: str,
) -> None:
    # 1. Admit original token request: forged value is stripped and real principal.auth is stamped.
    token_principal = Principal(
        user_id=USER_ID,
        auth=token_auth,
        computer_id="comp-1" if token_auth == "computer" else None,
    )
    admitted = await _admit_with_principal(
        token_principal, _say(turn_sender_token="forged"), is_service=False
    )
    assert admitted.body.turn_sender_token == token_auth

    # 2. Running turn intercepts it as a steer via wait_or_steer -> hook_outbox payload.
    manager = create_autospec(LocalRunExecutor, instance=True)
    manager.wait_for_admission.return_value = (
        "running",
        {"conversation_response_id": "run-live"},
    )
    admit_steer_mock = create_autospec(
        steers_db.admit_steer,
        return_value={"state": "accepted", "position": 1, "job_id": JOB_ID},
    )
    dedup_mock = create_autospec(
        admission_gate.dedup_retransmit_or_raise, return_value=None
    )
    with (
        patch.object(steers_db, "admit_steer", admit_steer_mock),
        patch.object(admission_gate, "dedup_retransmit_or_raise", dedup_mock),
    ):
        ready, event = await admission_gate.wait_or_steer(
            manager,
            THREAD_ID,
            "change default model to model-b",
            USER_ID,
            workspace_id=WORKSPACE_ID,
            platform=admitted.body.platform,
            turn_sender_token=admitted.body.turn_sender_token,
        )
    assert ready is False
    assert event and "steering_accepted" in event
    stored_payload = admit_steer_mock.await_args.kwargs["payload"]
    assert stored_payload[TURN_SENDER_TOKEN_KEY] == token_auth

    # 3. Running turn finishes without reading the steer; execute_steer promotes it.
    post_mock = create_autospec(
        notify_turn.post_notification_turn,
        return_value=("dispatched", "run-promoted"),
    )
    row = {
        "id": JOB_ID,
        "status": "claimed",
        "attempts": 1,
        "run_id": "run-live",
        "payload": stored_payload,
    }
    job = {
        "hook_outbox_id": JOB_ID,
        "attempts": 1,
        "idempotency_key": "steer:k-525",
        "conversation_thread_id": THREAD_ID,
    }
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                steers_db,
                "get_steer_job",
                create_autospec(steers_db.get_steer_job, return_value=row),
            )
        )
        stack.enter_context(
            patch.object(
                steers_db,
                "finish_claimed_steer",
                create_autospec(steers_db.finish_claimed_steer, return_value=True),
            )
        )
        stack.enter_context(
            patch.object(
                parking_db,
                "defer_claimed_job",
                create_autospec(parking_db.defer_claimed_job, return_value="pending"),
            )
        )
        stack.enter_context(
            patch.object(
                outbox_db,
                "extend_job_lease",
                create_autospec(outbox_db.extend_job_lease, return_value=True),
            )
        )
        stack.enter_context(
            patch.object(
                tl_db,
                "get_latest_attempt",
                create_autospec(
                    tl_db.get_latest_attempt, return_value={"status": "completed"}
                ),
            )
        )
        stack.enter_context(
            patch.object(
                tl_db,
                "get_run",
                create_autospec(tl_db.get_run, return_value={"id": "run-promoted"}),
            )
        )
        stack.enter_context(
            patch.object(
                notify_turn,
                "park_while_thread_busy",
                create_autospec(notify_turn.park_while_thread_busy, return_value=False),
            )
        )
        stack.enter_context(
            patch.object(
                notify_turn,
                "park_while_computer_away",
                create_autospec(notify_turn.park_while_computer_away, return_value=False),
            )
        )
        stack.enter_context(patch.object(notify_turn, "post_notification_turn", post_mock))
        await steer_executor.execute_steer(job)

    promoted_body = post_mock.await_args.kwargs["body"]
    assert promoted_body[TURN_SENDER_TOKEN_KEY] == token_auth

    # 4. Internal service POST arrives at _admit -> _handle_send_message -> build_graph_config.
    service_principal = Principal(user_id=USER_ID, auth="service")
    promoted_turn = await _admit_with_principal(
        service_principal, ChatRequest.model_validate(promoted_body), is_service=True
    )
    assert promoted_turn.body.turn_sender_token == token_auth

    run_meta: dict[str, Any] = {}
    extra_cfg = apply_turn_sender_token(
        run_meta, None, service_principal, promoted_turn.body
    )
    assert run_meta[TURN_SENDER_TOKEN_KEY] == token_auth
    assert extra_cfg == {TURN_SENDER_TOKEN_KEY: token_auth}
    assert await resolve_retried_turn_origin(THREAD_ID, {"metadata": run_meta}) == "cli"

    graph_config = build_graph_config(
        thread_id=THREAD_ID,
        user_id=USER_ID,
        workspace_id=WORKSPACE_ID,
        timezone_str="UTC",
        token_callback=None,
        request=promoted_turn.body,
        effective_model="model-a",
        extra_configurable=extra_cfg,
        from_server=True,
    )
    assert graph_config["metadata"]["origin"] == "user"
    assert not is_user_started_turn(graph_config)

    # 5. Account-defaults confirmation card must NOT appear on the promoted token turn.
    confirm = create_autospec(real_hitl_confirm, side_effect=AssertionError("no card"))
    text, write = await _invoke_set_account_default(graph_config, confirm=confirm)
    assert text.startswith("拒绝修改")
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_web_user_steer_promoted_to_turn_stays_user_started_turn() -> None:
    # 1. Web user sends a steer (even if a spoofed turn_sender_token is sent, it is stripped).
    web_principal = Principal(user_id=USER_ID, auth="session")
    admitted = await _admit_with_principal(
        web_principal, _say(turn_sender_token="pat"), is_service=False
    )
    assert admitted.body.turn_sender_token is None

    # 2. Enqueued steer payload carries no turn_sender_token.
    manager = create_autospec(LocalRunExecutor, instance=True)
    manager.wait_for_admission.return_value = (
        "running",
        {"conversation_response_id": "run-live"},
    )
    admit_steer_mock = create_autospec(
        steers_db.admit_steer,
        return_value={"state": "accepted", "position": 1, "job_id": JOB_ID},
    )
    dedup_mock = create_autospec(
        admission_gate.dedup_retransmit_or_raise, return_value=None
    )
    with (
        patch.object(steers_db, "admit_steer", admit_steer_mock),
        patch.object(admission_gate, "dedup_retransmit_or_raise", dedup_mock),
    ):
        ready, _event = await admission_gate.wait_or_steer(
            manager,
            THREAD_ID,
            "change default model to model-b",
            USER_ID,
            workspace_id=WORKSPACE_ID,
            platform=admitted.body.platform,
            turn_sender_token=admitted.body.turn_sender_token,
        )
    assert ready is False
    stored_payload = admit_steer_mock.await_args.kwargs["payload"]
    assert TURN_SENDER_TOKEN_KEY not in stored_payload

    # 3. Promoted turn body carries no turn_sender_token.
    post_mock = create_autospec(
        notify_turn.post_notification_turn,
        return_value=("dispatched", "run-promoted"),
    )
    row = {
        "id": JOB_ID,
        "status": "claimed",
        "attempts": 1,
        "run_id": "run-live",
        "payload": stored_payload,
    }
    job = {
        "hook_outbox_id": JOB_ID,
        "attempts": 1,
        "idempotency_key": "steer:k-525-web",
        "conversation_thread_id": THREAD_ID,
    }
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                steers_db,
                "get_steer_job",
                create_autospec(steers_db.get_steer_job, return_value=row),
            )
        )
        stack.enter_context(
            patch.object(
                steers_db,
                "finish_claimed_steer",
                create_autospec(steers_db.finish_claimed_steer, return_value=True),
            )
        )
        stack.enter_context(
            patch.object(
                parking_db,
                "defer_claimed_job",
                create_autospec(parking_db.defer_claimed_job, return_value="pending"),
            )
        )
        stack.enter_context(
            patch.object(
                outbox_db,
                "extend_job_lease",
                create_autospec(outbox_db.extend_job_lease, return_value=True),
            )
        )
        stack.enter_context(
            patch.object(
                tl_db,
                "get_latest_attempt",
                create_autospec(
                    tl_db.get_latest_attempt, return_value={"status": "completed"}
                ),
            )
        )
        stack.enter_context(
            patch.object(
                tl_db,
                "get_run",
                create_autospec(tl_db.get_run, return_value={"id": "run-promoted"}),
            )
        )
        stack.enter_context(
            patch.object(
                notify_turn,
                "park_while_thread_busy",
                create_autospec(notify_turn.park_while_thread_busy, return_value=False),
            )
        )
        stack.enter_context(
            patch.object(
                notify_turn,
                "park_while_computer_away",
                create_autospec(notify_turn.park_while_computer_away, return_value=False),
            )
        )
        stack.enter_context(patch.object(notify_turn, "post_notification_turn", post_mock))
        await steer_executor.execute_steer(job)

    promoted_body = post_mock.await_args.kwargs["body"]
    assert TURN_SENDER_TOKEN_KEY not in promoted_body

    # 4. Internal service POST stays a user-started turn and can show the confirmation card.
    service_principal = Principal(user_id=USER_ID, auth="service")
    promoted_turn = await _admit_with_principal(
        service_principal, ChatRequest.model_validate(promoted_body), is_service=True
    )
    assert promoted_turn.body.turn_sender_token is None

    run_meta: dict[str, Any] = {}
    extra_cfg = apply_turn_sender_token(
        run_meta, None, service_principal, promoted_turn.body
    )
    assert TURN_SENDER_TOKEN_KEY not in run_meta
    assert extra_cfg is None

    graph_config = build_graph_config(
        thread_id=THREAD_ID,
        user_id=USER_ID,
        workspace_id=WORKSPACE_ID,
        timezone_str="UTC",
        token_callback=None,
        request=promoted_turn.body,
        effective_model="model-a",
        extra_configurable=extra_cfg,
        from_server=True,
    )
    assert is_user_started_turn(graph_config)

    confirm = create_autospec(real_hitl_confirm, return_value=(False, {}))
    _text, write = await _invoke_set_account_default(graph_config, confirm=confirm)
    confirm.assert_called_once()
    write.assert_not_awaited()
