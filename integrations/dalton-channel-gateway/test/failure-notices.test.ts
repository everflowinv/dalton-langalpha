import { describe, expect, it, vi } from "vitest";
import type { I6AuthorizeAndClaimResponse } from "../src/backend-client.js";
import type { ChannelAdapter } from "../src/channels/adapter.js";
import { FakeChannelAdapter } from "../src/channels/fake-adapter.js";
import { loadConfig } from "../src/config.js";
import type { DataTaskAuthorizePlanResponse } from "../src/data-task-notification-types.js";
import { createGatewayApp } from "../src/server.js";
import type { ChannelPlatform } from "../src/types.js";
import {
  createMockBackend,
  fetchGatewayServer,
  TEST_SERVICE_TOKEN,
} from "./helpers.js";

const RECEIPT_ID = "aaaaaaaa-1111-4222-8333-444444444444";
const CLAIM_TOKEN = "bbbbbbbb-1111-4222-8333-444444444444";
const FEISHU_TARGET = "feishu:user:ou_alice";
const FAILURE_CARD = {
  schema: "2.0",
  header: { title: { tag: "plain_text", content: "定时任务执行失败提醒" }, template: "red" },
  body: { elements: [{ tag: "markdown", content: "**原因**：订阅模型配额已用尽" }] },
};

function makeApp(
  backend: ReturnType<typeof createMockBackend>,
  adapters: Map<ChannelPlatform, ChannelAdapter>,
) {
  const config = loadConfig({
    GATEWAY_HOST: "127.0.0.1",
    GATEWAY_PORT: "0",
    DALTON_GATEWAY_MODE: "outgoing",
    INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
    DALTON_BACKEND_URL: "http://127.0.0.1:8000",
  });
  return createGatewayApp({ config, backend, adapters });
}

function failureNoticePlan(): DataTaskAuthorizePlanResponse {
  return {
    authorized: true,
    status: "authorized",
    run_id: RECEIPT_ID,
    owner_user_id: "user-1",
    platform: "feishu",
    target_kind: "dm",
    requested_target: FEISHU_TARGET,
    canonical_target_address: FEISHU_TARGET,
    recipient_id: "ou_alice",
    items: [
      {
        item_index: 0,
        delivery_key: `failure_notice:${RECEIPT_ID}:item:0`,
        kind: "feishu_card",
        card: FAILURE_CARD,
        images: [],
      },
    ],
  };
}

describe("failure notice gateway route & automation finish 503", () => {
  it("POST /internal/failure-notices rejects invalid payload and extra fields", async () => {
    const backend = createMockBackend();
    const feishu = new FakeChannelAdapter("feishu");
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    const resMissing = await fetchGatewayServer(
      app,
      "http://127.0.0.1/internal/failure-notices",
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ target_receipt_id: RECEIPT_ID }),
      },
    );
    expect(resMissing.status).toBe(400);

    const resExtra = await fetchGatewayServer(
      app,
      "http://127.0.0.1/internal/failure-notices",
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          target_receipt_id: RECEIPT_ID,
          claim_token: CLAIM_TOKEN,
          card: FAILURE_CARD,
        }),
      },
    );
    expect(resExtra.status).toBe(400);
    expect(backend.authorizeFailureNoticePlan).not.toHaveBeenCalled();
  });

  it("POST /internal/failure-notices forwards claim_token to plan and I-6 authorize-and-claim", async () => {
    const backend = createMockBackend();
    vi.spyOn(backend, "authorizeFailureNoticePlan").mockResolvedValueOnce(failureNoticePlan());
    const claimResp: I6AuthorizeAndClaimResponse = {
      claim_status: "claimed",
      platform: "feishu",
      recipient_id: "ou_alice",
      target_address: FEISHU_TARGET,
      is_current: false,
      home_workspace_id: "ws-home",
      weixin_context_token: null,
    };
    vi.spyOn(backend, "authorizeAndClaimDelivery").mockResolvedValueOnce(claimResp);

    const feishu = new FakeChannelAdapter("feishu");
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    const res = await fetchGatewayServer(
      app,
      "http://127.0.0.1/internal/failure-notices",
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          target_receipt_id: RECEIPT_ID,
          claim_token: CLAIM_TOKEN,
        }),
      },
    );
    expect(res.status).toBe(200);
    const data = (await res.json()) as { ok: boolean; status: string; items_sent: number };
    expect(data.ok).toBe(true);
    expect(data.status).toBe("sent");
    expect(data.items_sent).toBe(1);

    expect(backend.authorizeFailureNoticePlan).toHaveBeenCalledWith({
      target_receipt_id: RECEIPT_ID,
      claim_token: CLAIM_TOKEN,
    });
    expect(backend.authorizeAndClaimDelivery).toHaveBeenCalledWith(
      expect.objectContaining({
        delivery_key: `failure_notice:${RECEIPT_ID}:item:0`,
        kind: "failure_notice",
        claim_token: CLAIM_TOKEN,
      }),
      undefined,
    );
    expect(feishu.sentCards.length).toBe(1);
  });

  it("POST /internal/failure-notices aborts without sending when I-6 denies expired claim_token", async () => {
    const backend = createMockBackend();
    vi.spyOn(backend, "authorizeFailureNoticePlan").mockResolvedValueOnce(failureNoticePlan());
    vi.spyOn(backend, "authorizeAndClaimDelivery").mockResolvedValueOnce({
      claim_status: "denied",
      status: "failed",
      code: "claim_expired_or_superseded",
      message: "Failure notice claim lease expired or was superseded.",
    });

    const feishu = new FakeChannelAdapter("feishu");
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    const res = await fetchGatewayServer(
      app,
      "http://127.0.0.1/internal/failure-notices",
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          target_receipt_id: RECEIPT_ID,
          claim_token: CLAIM_TOKEN,
        }),
      },
    );
    expect(res.status).toBe(200);
    const data = (await res.json()) as { ok: boolean; status: string; code: string };
    expect(data.ok).toBe(false);
    expect(data.status).toBe("failed");
    expect(data.code).toBe("claim_expired_or_superseded");
    expect(feishu.sentCards.length).toBe(0);
  });

  it("executeAutomationRunFinishDetailed returns 503 and leaves run unsealed on transient noticeRes failure when failure_notice_enabled is true", async () => {
    const backend = createMockBackend();
    const execId = "cccccccc-1111-4222-8333-444444444444";
    const finishSpy = vi.spyOn(backend, "finishAutomationRun").mockResolvedValue({
      status: 200,
      data: {
        execution_id: execId,
        user_id: "user-1",
        workspace_id: null,
        thread_id: "thread-1",
        automation_name: "Daily Brief",
        status: "finishing",
        previous_status: "registered",
        finish_status: "failed",
        final_text: null,
        failure_notice_enabled: true,
        targets: [
          {
            entry: "feishu:@me",
            address: "feishu:@me",
            name: "Alice DM",
            ok: true,
            message: null,
          },
        ],
      },
    });

    const feishu = new FakeChannelAdapter("feishu");
    // Disconnected adapter makes executeDelivery return { status: "failed", code: "unavailable" }
    vi.spyOn(feishu, "isConnected").mockReturnValue(false);
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    const res = await fetchGatewayServer(
      app,
      `http://127.0.0.1/agent/automation-runs/${execId}/finish`,
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "X-User-Id": "user-1",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          status: "failed",
          thread_id: "thread-1",
          final_text: null,
        }),
      },
    );
    expect(res.status).toBe(503);
    const data = (await res.json()) as { retryable?: boolean };
    expect(data.retryable).toBe(true);
    // Must only have called mark_finished: false (never sealed mark_finished: true)
    expect(finishSpy).toHaveBeenCalledTimes(1);
    expect(finishSpy.mock.calls[0]?.[1]?.mark_finished).toBe(false);
  });

  it("executeAutomationRunFinishDetailed seals run and returns 200 on transient noticeRes failure when failure_notice_enabled is false (default)", async () => {
    const backend = createMockBackend();
    const execId = "cceeeeee-1111-4222-8333-444444444444";
    const finishSpy = vi
      .spyOn(backend, "finishAutomationRun")
      .mockResolvedValueOnce({
        status: 200,
        data: {
          execution_id: execId,
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Daily Brief",
          status: "finishing",
          previous_status: "registered",
          finish_status: "failed",
          final_text: null,
          failure_notice_enabled: false,
          targets: [
            {
              entry: "feishu:@me",
              address: "feishu:@me",
              name: "Alice DM",
              ok: true,
              message: null,
            },
          ],
        },
      })
      .mockResolvedValueOnce({
        status: 200,
        data: {
          execution_id: execId,
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Daily Brief",
          status: "finished",
          previous_status: "finishing",
          finish_status: "failed",
          final_text: null,
          targets: [],
        },
      });

    const feishu = new FakeChannelAdapter("feishu");
    vi.spyOn(feishu, "isConnected").mockReturnValue(false);
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    const res = await fetchGatewayServer(
      app,
      `http://127.0.0.1/agent/automation-runs/${execId}/finish`,
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "X-User-Id": "user-1",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          status: "failed",
          thread_id: "thread-1",
          final_text: null,
        }),
      },
    );
    expect(res.status).toBe(200);
    expect(finishSpy).toHaveBeenCalledTimes(2);
    expect(finishSpy.mock.calls[1]?.[1]?.mark_finished).toBe(true);
  });

  it("executeAutomationRunFinishDetailed seals run and returns 200 when final_attempt is true despite transient noticeRes failure", async () => {
    const backend = createMockBackend();
    const execId = "ccffffff-1111-4222-8333-444444444444";
    const finishSpy = vi
      .spyOn(backend, "finishAutomationRun")
      .mockResolvedValueOnce({
        status: 200,
        data: {
          execution_id: execId,
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Daily Brief",
          status: "finishing",
          previous_status: "registered",
          finish_status: "failed",
          final_text: null,
          failure_notice_enabled: true,
          targets: [
            {
              entry: "feishu:@me",
              address: "feishu:@me",
              name: "Alice DM",
              ok: true,
              message: null,
            },
          ],
        },
      })
      .mockResolvedValueOnce({
        status: 200,
        data: {
          execution_id: execId,
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Daily Brief",
          status: "finished",
          previous_status: "finishing",
          finish_status: "failed",
          final_text: null,
          targets: [],
        },
      });

    const feishu = new FakeChannelAdapter("feishu");
    vi.spyOn(feishu, "isConnected").mockReturnValue(false);
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    const res = await fetchGatewayServer(
      app,
      `http://127.0.0.1/agent/automation-runs/${execId}/finish`,
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "X-User-Id": "user-1",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          status: "failed",
          thread_id: "thread-1",
          final_text: null,
          final_attempt: true,
        }),
      },
    );
    expect(res.status).toBe(200);
    expect(finishSpy).toHaveBeenCalledTimes(2);
    expect(finishSpy.mock.calls[1]?.[1]?.mark_finished).toBe(true);
  });

  it("startup recovery executeAutomationRunFinish seals run on unknown/in_flight notice and retries boundedly on unavailable", async () => {
    const backend = createMockBackend();
    const execUnknown = "eeeeeeee-1111-4222-8333-444444444444";
    const finishSpy = vi.spyOn(backend, "finishAutomationRun").mockResolvedValue({
      status: 200,
      data: {
        execution_id: execUnknown,
        user_id: "user-1",
        workspace_id: null,
        thread_id: "thread-1",
        automation_name: "Daily Brief",
        status: "finished",
        previous_status: "finishing",
        finish_status: "failed",
        final_text: null,
        targets: [],
      },
    });
    vi.spyOn(backend, "authorizeAndClaimDelivery").mockResolvedValueOnce({
      claim_status: "in_flight_or_unknown",
      status: "unknown",
      code: "in_flight",
      message: "Earlier attempt still unknown.",
      platform: "feishu",
      target_address: "feishu:@me",
      is_current: false,
    });

    const feishu = new FakeChannelAdapter("feishu");
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    await app.agentRoutes.executeAutomationRunFinish({
      executionId: execUnknown,
      userId: "user-1",
      threadId: "thread-1",
      automationName: "Daily Brief",
      finishStatus: "failed",
      finalText: null,
      failureNoticeEnabled: true,
      recoveryRetryDelayMs: 0,
      targets: [{ entry: "feishu:@me", address: "feishu:@me", name: "Alice DM", ok: true, message: null }],
    });
    expect(finishSpy).toHaveBeenCalledTimes(1);
    expect(finishSpy.mock.calls[0]?.[1]?.mark_finished).toBe(true);

    // On genuinely retryable unavailable error during startup recovery, retries once then seals
    const execUnavailable = "ffffffff-1111-4222-8333-444444444444";
    finishSpy.mockClear();
    vi.spyOn(feishu, "isConnected").mockReturnValue(false);
    await app.agentRoutes.executeAutomationRunFinish({
      executionId: execUnavailable,
      userId: "user-1",
      threadId: "thread-1",
      automationName: "Daily Brief",
      finishStatus: "failed",
      finalText: null,
      failureNoticeEnabled: true,
      recoveryRetryDelayMs: 0,
      targets: [{ entry: "feishu:@me", address: "feishu:@me", name: "Alice DM", ok: true, message: null }],
    });
    expect(finishSpy).toHaveBeenCalledTimes(1);
    expect(finishSpy.mock.calls[0]?.[1]?.mark_finished).toBe(true);
  });

  it("executeAutomationRunFinishDetailed seals run and returns 200 on permanent noticeRes denial", async () => {
    const backend = createMockBackend();
    const execId = "dddddddd-1111-4222-8333-444444444444";
    const finishSpy = vi
      .spyOn(backend, "finishAutomationRun")
      .mockResolvedValueOnce({
        status: 200,
        data: {
          execution_id: execId,
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Daily Brief",
          status: "finishing",
          previous_status: "registered",
          finish_status: "failed",
          final_text: null,
          targets: [
            {
              entry: "feishu:@me",
              address: "feishu:@me",
              name: "Alice DM",
              ok: true,
              message: null,
            },
          ],
        },
      })
      .mockResolvedValueOnce({
        status: 200,
        data: {
          execution_id: execId,
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Daily Brief",
          status: "finished",
          previous_status: "finishing",
          finish_status: "failed",
          final_text: null,
          targets: [],
        },
      });
    vi.spyOn(backend, "authorizeAndClaimDelivery").mockResolvedValueOnce({
      claim_status: "denied",
      status: "failed",
      code: "not_allowed",
      message: "Target not permitted",
    });

    const feishu = new FakeChannelAdapter("feishu");
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    const res = await fetchGatewayServer(
      app,
      `http://127.0.0.1/agent/automation-runs/${execId}/finish`,
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "X-User-Id": "user-1",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          status: "failed",
          thread_id: "thread-1",
          final_text: null,
        }),
      },
    );
    expect(res.status).toBe(200);
    expect(finishSpy).toHaveBeenCalledTimes(2);
    expect(finishSpy.mock.calls[1]?.[1]?.mark_finished).toBe(true);
  });

  it("returns 503 retryable and retains pending finalization recovery when mark_finished=true fails transiently", async () => {
    const backend = createMockBackend();
    const execId = "99999999-1111-4222-8333-444444444444";
    const claimRow = {
      status: 200,
      data: {
        execution_id: execId,
        user_id: "user-1",
        workspace_id: null,
        thread_id: "thread-1",
        automation_name: "Daily Brief",
        status: "finishing" as const,
        previous_status: "registered" as const,
        finish_status: "failed" as const,
        final_text: null,
        failure_notice_enabled: true,
        targets: [
          {
            entry: "feishu:@me",
            address: "feishu:@me",
            name: "Alice DM",
            ok: true,
            message: null,
          },
        ],
      },
    };
    const finishedRow = {
      status: 200,
      data: {
        ...claimRow.data,
        status: "finished" as const,
        previous_status: "finishing" as const,
        targets: [],
      },
    };
    const { BackendHttpError } = await import("../src/backend-client.js");
    const finishSpy = vi
      .spyOn(backend, "finishAutomationRun")
      // Attempt 1: mark_finished=false succeeds, mark_finished=true hits transient 503
      .mockResolvedValueOnce(claimRow)
      .mockRejectedValueOnce(new BackendHttpError("db timeout on mark_finished", 503, null))
      // Recovery via retryPendingFinalization succeeds
      .mockResolvedValueOnce(finishedRow);

    const feishu = new FakeChannelAdapter("feishu");
    const sendSpy = vi.spyOn(feishu, "sendTextChunk");
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));

    try {
      const res1 = await fetchGatewayServer(
        app,
        `http://127.0.0.1/agent/automation-runs/${execId}/finish`,
        {
          method: "POST",
          headers: {
            "X-Service-Token": TEST_SERVICE_TOKEN,
            "X-User-Id": "user-1",
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            status: "failed",
            thread_id: "thread-1",
            final_text: null,
          }),
        },
      );
      // Must return 503 retryable (not 500) so backend automation_delivery retries normally
      expect(res1.status).toBe(503);
      const body1 = (await res1.json()) as { retryable?: boolean; targets?: unknown[] };
      expect(body1.retryable).toBe(true);
      expect(sendSpy).toHaveBeenCalledTimes(1);
      // Unfinished mark_finished=true write is retained for recovery
      expect(app.agentRoutes.pendingFinalizations.has(execId)).toBe(true);

      // Recovery entry completes mark_finished=true without resending notice
      const recovered = await app.agentRoutes.retryPendingFinalization(execId);
      expect(recovered).toBe(true);
      expect(app.agentRoutes.pendingFinalizations.has(execId)).toBe(false);
      expect(sendSpy).toHaveBeenCalledTimes(1);
      expect(finishSpy).toHaveBeenCalledTimes(3);
      expect(finishSpy.mock.calls[2]?.[1]?.mark_finished).toBe(true);
    } finally {
      app.agentRoutes.dispose();
    }
  });

  it("startup recovery executeAutomationRunFinish retries transient mark_finished=true failure and keeps recovery entry if still failing", async () => {
    const backend = createMockBackend();
    const execId = "88888888-1111-4222-8333-444444444444";
    const { BackendHttpError } = await import("../src/backend-client.js");
    const finishSpy = vi
      .spyOn(backend, "finishAutomationRun")
      .mockRejectedValueOnce(new BackendHttpError("transient db error 1", 503, null))
      .mockRejectedValueOnce(new BackendHttpError("transient db error 2", 503, null))
      .mockResolvedValueOnce({
        status: 200,
        data: {
          execution_id: execId,
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Daily Brief",
          status: "finished",
          previous_status: "finishing",
          finish_status: "failed",
          final_text: null,
          targets: [],
        },
      });

    const feishu = new FakeChannelAdapter("feishu");
    const app = makeApp(backend, new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]));
    try {
      await app.agentRoutes.executeAutomationRunFinish({
        executionId: execId,
        userId: "user-1",
        threadId: "thread-1",
        automationName: "Daily Brief",
        finishStatus: "failed",
        finalText: null,
        failureNoticeEnabled: true,
        recoveryRetryDelayMs: 0,
        targets: [
          {
            entry: "feishu:@me",
            address: "feishu:@me",
            name: "Alice DM",
            ok: true,
            message: null,
          },
        ],
      });
      // Tried twice during recovery, still retained in pendingFinalizations for subsequent flush
      expect(finishSpy).toHaveBeenCalledTimes(2);
      expect(app.agentRoutes.pendingFinalizations.has(execId)).toBe(true);

      const flushed = await app.agentRoutes.flushPendingFinalizations();
      expect(flushed).toBe(1);
      expect(app.agentRoutes.pendingFinalizations.has(execId)).toBe(false);
      expect(finishSpy).toHaveBeenCalledTimes(3);
    } finally {
      app.agentRoutes.dispose();
    }
  });

  it("periodic sweeper automatically flushes pendingFinalizations after retries exhaust and cleans up on stop()", async () => {
    const defaultCfg = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "outgoing",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });
    expect(defaultCfg.pendingFinalizeFlushIntervalMs).toBe(30_000);

    const customCfg = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "outgoing",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      DALTON_PENDING_FINALIZE_FLUSH_INTERVAL_MS: "25",
    });
    expect(customCfg.pendingFinalizeFlushIntervalMs).toBe(25);

    const backend = createMockBackend();
    const execId = "99999999-1111-4222-8333-444444444444";
    const { BackendHttpError } = await import("../src/backend-client.js");
    const finishSpy = vi
      .spyOn(backend, "finishAutomationRun")
      // Recovery attempt 1 + recovery retry 2 fail with 503 (exhausting startup recovery retries)
      .mockRejectedValueOnce(new BackendHttpError("db down 1", 503, null))
      .mockRejectedValueOnce(new BackendHttpError("db down 2", 503, null))
      // First periodic sweep tick still sees 503 -> entry stays pending
      .mockRejectedValueOnce(new BackendHttpError("db still down 3", 503, null))
      // Next periodic sweep tick succeeds after DB recovers -> seals run to finished!
      .mockResolvedValueOnce({
        status: 200,
        data: {
          execution_id: execId,
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Daily Brief",
          status: "finished",
          previous_status: "finishing",
          finish_status: "failed",
          final_text: null,
          targets: [],
        },
      });

    const feishu = new FakeChannelAdapter("feishu");
    const app = createGatewayApp({
      config: customCfg,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]),
    });

    await app.start();
    try {
      expect(app.agentRoutes.isPendingFinalizationSweeperRunning()).toBe(true);

      await app.agentRoutes.executeAutomationRunFinish({
        executionId: execId,
        userId: "user-1",
        threadId: "thread-1",
        automationName: "Daily Brief",
        finishStatus: "failed",
        finalText: null,
        failureNoticeEnabled: true,
        recoveryRetryDelayMs: 0,
        targets: [
          {
            entry: "feishu:@me",
            address: "feishu:@me",
            name: "Alice DM",
            ok: true,
            message: null,
          },
        ],
      });
      // Recovery exhausted its immediate attempts and left entry in pendingFinalizations.
      expect(app.agentRoutes.pendingFinalizations.has(execId)).toBe(true);
      // Force attempts past MAX_PENDING_FINALIZE_RETRIES so only the periodic sweeper can settle it.
      const pending = app.agentRoutes.pendingFinalizations.get(execId);
      if (pending) {
        pending.attempts = 10;
      }

      // Wait for periodic sweeper ticks to flush automatically without manual flushPendingFinalizations().
      const deadline = Date.now() + 2_000;
      while (app.agentRoutes.pendingFinalizations.has(execId) && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      expect(app.agentRoutes.pendingFinalizations.has(execId)).toBe(false);
      expect(finishSpy.mock.calls.length).toBeGreaterThanOrEqual(4);
      expect(finishSpy.mock.calls.at(-1)?.[1]?.mark_finished).toBe(true);
    } finally {
      await app.stop();
    }

    // Shutdown cleans up the periodic timer and stops further ticks.
    expect(app.agentRoutes.isPendingFinalizationSweeperRunning()).toBe(false);
    const callsAfterStop = finishSpy.mock.calls.length;
    app.agentRoutes.pendingFinalizations.set("post-stop-exec", {
      executionId: "post-stop-exec",
      userId: "user-1",
      status: "failed",
      threadId: "thread-1",
      finalText: null,
      targets: [],
      attempts: 10,
    });
    await new Promise((resolve) => setTimeout(resolve, 80));
    expect(finishSpy.mock.calls.length).toBe(callsAfterStop);
  });

  it("DALTON_PENDING_FINALIZE_FLUSH_INTERVAL_MS=0 disables the periodic sweeper timer", async () => {
    const disabledCfg = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "outgoing",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      DALTON_PENDING_FINALIZE_FLUSH_INTERVAL_MS: "0",
    });
    expect(disabledCfg.pendingFinalizeFlushIntervalMs).toBe(0);

    const backend = createMockBackend();
    const feishu = new FakeChannelAdapter("feishu");
    const app = createGatewayApp({
      config: disabledCfg,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]),
    });
    await app.start();
    try {
      expect(app.agentRoutes.isPendingFinalizationSweeperRunning()).toBe(false);
    } finally {
      await app.stop();
    }
  });

  it("periodic sweeper recovers DB finishing runs via listFinishingAutomationRuns with dedup and skips when switch is OFF", async () => {
    const execId = "aaaaaaaa-1111-4222-8333-444444444444";
    const dbRow = {
      execution_id: execId,
      user_id: "user-1",
      workspace_id: null,
      thread_id: "thread-db-1",
      run_id: null,
      automation_name: "DB Finishing Brief",
      entries: ["feishu:@me"],
      status: "finishing" as const,
      finish_status: "failed" as const,
      final_text: null,
      failure_notice_enabled: true,
      targets: [
        {
          entry: "feishu:@me",
          address: "feishu:@me",
          name: "Alice DM",
          ok: true,
          message: null,
        },
      ],
    };

    // Case A: Switch OFF (failure_notice_enabled: false) -> periodic sweeper skips DB recovery
    const backendOff = createMockBackend();
    backendOff.listFinishingAutomationRuns = vi.fn(async () => ({
      automation_runs: [dbRow],
      failure_notice_enabled: false,
    }));
    const finishSpyOff = vi.spyOn(backendOff, "finishAutomationRun");
    const feishuOff = new FakeChannelAdapter("feishu");
    const appOff = makeApp(
      backendOff,
      new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishuOff]]),
    );
    try {
      const settledOff = await appOff.agentRoutes.flushPendingFinalizations({
        fromPeriodicSweeper: true,
      });
      expect(settledOff).toBe(0);
      expect(finishSpyOff).not.toHaveBeenCalled();
    } finally {
      appOff.agentRoutes.dispose();
    }

    // Case B: Switch ON -> periodic sweeper lists DB finishing runs even when pendingFinalizations
    // is empty, executes finish delivery with dedup, and seals the run with mark_finished=true.
    const dbState: { status: "finishing" | "finished" } = { status: "finishing" };
    const backendOn = createMockBackend();
    backendOn.listFinishingAutomationRuns = vi.fn(async () => ({
      automation_runs: dbState.status === "finishing" ? [dbRow] : [],
      failure_notice_enabled: true,
    }));
    const finishSpyOn = vi
      .spyOn(backendOn, "finishAutomationRun")
      .mockImplementation(async (id, req) => {
        if (req.mark_finished) {
          dbState.status = "finished";
        }
        return {
          status: 200,
          data: {
            execution_id: id,
            user_id: "user-1",
            workspace_id: null,
            thread_id: "thread-db-1",
            automation_name: "DB Finishing Brief",
            status: dbState.status,
            previous_status: "finishing",
            finish_status: "failed",
            final_text: null,
            targets: req.targets ?? [],
          },
        };
      });
    const feishuOn = new FakeChannelAdapter("feishu");
    const appOn = createGatewayApp({
      config: loadConfig({
        GATEWAY_HOST: "127.0.0.1",
        GATEWAY_PORT: "0",
        DALTON_GATEWAY_MODE: "outgoing",
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_BACKEND_URL: "http://127.0.0.1:8000",
        DALTON_PENDING_FINALIZE_FLUSH_INTERVAL_MS: "25",
      }),
      backend: backendOn,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishuOn]]),
    });
    await appOn.start();
    try {
      expect(appOn.agentRoutes.pendingFinalizations.size).toBe(0);
      const deadline = Date.now() + 2_000;
      while (dbState.status !== "finished" && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
      expect(dbState.status).toBe("finished");
      expect(finishSpyOn).toHaveBeenCalledTimes(1);
      expect(finishSpyOn.mock.calls[0]?.[1]?.mark_finished).toBe(true);
      expect(feishuOn.sentTexts.length).toBe(1);
    } finally {
      await appOn.stop();
    }
  });

  it("periodic sweeper skips in-memory pendingFinalizations whose notBefore has not elapsed", async () => {
    const backend = createMockBackend();
    const finishSpy = vi.spyOn(backend, "finishAutomationRun");
    const feishu = new FakeChannelAdapter("feishu");
    const app = makeApp(
      backend,
      new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]),
    );
    try {
      const futureExec = "bbbbbbbb-1111-4222-8333-444444444444";
      app.agentRoutes.pendingFinalizations.set(futureExec, {
        executionId: futureExec,
        userId: "user-1",
        status: "failed",
        threadId: "thread-1",
        finalText: null,
        targets: [],
        attempts: 1,
        notBefore: Date.now() + 60_000,
        failureNoticeEnabled: true,
      });

      const skipped = await app.agentRoutes.flushPendingFinalizations({
        fromPeriodicSweeper: true,
      });
      expect(skipped).toBe(0);
      expect(finishSpy).not.toHaveBeenCalled();
      expect(app.agentRoutes.pendingFinalizations.has(futureExec)).toBe(true);

      // Once notBefore has elapsed, flush settles it immediately
      app.agentRoutes.pendingFinalizations.get(futureExec)!.notBefore = Date.now() - 1;
      const settled = await app.agentRoutes.flushPendingFinalizations({
        fromPeriodicSweeper: true,
      });
      expect(settled).toBe(1);
      expect(finishSpy).toHaveBeenCalledTimes(1);
      expect(app.agentRoutes.pendingFinalizations.has(futureExec)).toBe(false);
    } finally {
      app.agentRoutes.dispose();
    }
  });

  it("leased HttpBackendClient attaches X-Gateway-Epoch on finishAutomationRun and listFinishingAutomationRuns and rejects stale or lost lease", async () => {
    const { HttpBackendClient } = await import("../src/backend-client.js");
    const { StaleGatewayEpochError } = await import("../src/gateway-lease.js");
    const seenHeaders: Array<{ url: string; epoch: string | null }> = [];
    let respondStale = false;

    const fakeFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const headersObj = (init?.headers ?? {}) as Record<string, string>;
      seenHeaders.push({
        url: String(input),
        epoch: headersObj["X-Gateway-Epoch"] ?? null,
      });
      if (respondStale) {
        return new Response(
          JSON.stringify({
            code: "stale_gateway_epoch",
            message: "Gateway epoch 7 is stale",
          }),
          { status: 409, headers: { "Content-Type": "application/json" } },
        );
      }
      if (String(input).endsWith("/automation-runs/finishing")) {
        return new Response(
          JSON.stringify({
            automation_runs: [],
            failure_notice_enabled: true,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          execution_id: "cccccccc-1111-4222-8333-444444444444",
          user_id: "user-1",
          workspace_id: null,
          thread_id: "thread-1",
          automation_name: "Epoch Test",
          status: "finished",
          previous_status: "finishing",
          finish_status: "failed",
          final_text: null,
          targets: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }) as unknown as typeof fetch;

    const client = new HttpBackendClient({
      baseUrl: "http://127.0.0.1:8000",
      serviceToken: TEST_SERVICE_TOKEN,
      fetchImpl: fakeFetch,
    });
    const leaseLostSpy = vi.fn();
    client.setOnStaleGatewayEpoch(leaseLostSpy);
    client.setGatewayEpoch(7);

    await client.listFinishingAutomationRuns();
    await client.finishAutomationRun(
      "cccccccc-1111-4222-8333-444444444444",
      { status: "failed", mark_finished: true },
      "user-1",
    );
    expect(seenHeaders.map((h) => h.epoch)).toEqual(["7", "7"]);

    // Backend rejects stale epoch with 409 -> throws StaleGatewayEpochError and notifies lease loss
    respondStale = true;
    await expect(
      client.finishAutomationRun(
        "cccccccc-1111-4222-8333-444444444444",
        { status: "failed", mark_finished: true },
        "user-1",
      ),
    ).rejects.toBeInstanceOf(StaleGatewayEpochError);
    expect(leaseLostSpy).toHaveBeenCalledTimes(1);

    // After lease is cleared (null), client refuses to send finish/list requests at all
    const callsBeforeLost = (fakeFetch as unknown as ReturnType<typeof vi.fn>).mock.calls.length;
    client.setGatewayEpoch(null);
    await expect(
      client.finishAutomationRun(
        "cccccccc-1111-4222-8333-444444444444",
        { status: "failed", mark_finished: true },
        "user-1",
      ),
    ).rejects.toBeInstanceOf(StaleGatewayEpochError);
    await expect(client.listFinishingAutomationRuns()).rejects.toBeInstanceOf(
      StaleGatewayEpochError,
    );
    expect((fakeFetch as unknown as ReturnType<typeof vi.fn>).mock.calls.length).toBe(
      callsBeforeLost,
    );
  });
});
