import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { vi } from "vitest";
import type {
  ActionTokenBindCardRequest,
  ActionTokenBindCardResponse,
  ActionTokenConsumeRequest,
  ActionTokenConsumeResponse,
  ActionTokenMintRequest,
  ActionTokenMintResponse,
  BackendClient,
  DispatchLivenessRunInfo,
  GatewayLeaseAcquireRequest,
  GatewayLeaseAcquireResponse,
  GatewayLeaseHeartbeatRequest,
  GatewayLeaseHeartbeatResponse,
  GatewayLeaseReleaseRequest,
  GatewayLeaseReleaseResponse,
  I1RegisterAndResolveRequest,
  I1RegisterAndResolveResponse,
  I2BindCodeConsumeRequest,
  I2BindCodeConsumeResponse,
  I3SessionCommandRequest,
  I3SessionCommandResponse,
  I4StateResponse,
  I5SettingsPutRequest,
  I5SettingsPutResult,
  I6AuthorizeAndClaimRequest,
  I6AuthorizeAndClaimResponse,
  I7DeliveriesProgressRequest,
  I7DeliveriesProgressResponse,
  I7InboundProgressRequest,
  I7InboundProgressResponse,
  I7RecoverResponse,
  I7SteersReconcileRequest,
  I7SteersReconcileResponse,
  I8AutomationRunFinishRequest,
  I8AutomationRunFinishResponse,
  I8AutomationRunStartRequest,
  I8AutomationRunStartResponse,
  InterruptResumeAckRequest,
  InterruptResumeAckResponse,
  SseEvent,
  SseOrErrorResponse,
  ThreadMessageDispatchPayload,
  ThreadRetryPayload,
  ThreadStatusInfo,
  WeixinAccountCursorUpdateRequest,
  WeixinAccountCursorUpdateResponse,
  WeixinAccountDetailResponse,
  WeixinAccountsReconcileResponse,
  WeixinAccountStatusUpdateRequest,
  WeixinAccountStatusUpdateResponse,
  WeixinLoginSessionGetResponse,
  WeixinLoginSessionPatchRequest,
  WeixinLoginSessionPatchResponse,
  WeixinPreflightSendRequest,
  WeixinPreflightSendResponse,
} from "../src/backend-client.js";
import type {
  ApprovalResumeClaimEvent,
  PatchApprovalCardTerminalOptions,
  PatchApprovalCardTerminalResult,
  SendApprovalCardOptions,
  SendApprovalCardResult,
} from "../src/channels/adapter.js";
import { FakeChannelAdapter } from "../src/channels/fake-adapter.js";
import {
  type GatewayConfig,
  loadConfig,
  type StatusFeedbackConfig,
} from "../src/config.js";
import { createGatewayApp, type GatewayApp } from "../src/server.js";
import type { ChannelPlatform } from "../src/types.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
export const FIXTURES_DIR = resolve(__dirname, "fixtures");

const fixtureFileCache = new Map<string, Record<string, unknown>>();

export function loadFixture<T = Record<string, unknown>>(filename: string): T {
  let cached = fixtureFileCache.get(filename);
  if (!cached) {
    const raw = readFileSync(join(FIXTURES_DIR, filename), "utf8");
    cached = JSON.parse(raw) as Record<string, unknown>;
    fixtureFileCache.set(filename, cached);
  }
  return structuredClone(cached) as T;
}

export function loadFixtureKey<T>(filename: string, key: string): T {
  const fileObj = loadFixture<Record<string, unknown>>(filename);
  if (!(key in fileObj)) {
    throw new Error(`Fixture key "${key}" not found in ${filename}`);
  }
  return structuredClone(fileObj[key]) as T;
}

export const TEST_SERVICE_TOKEN =
  "0123456789abcdef0123456789abcdef_valid_token";
export const USER_ID = "user_alice_123";
export const THREAD_ID = "11111111-2222-3333-4444-555555555555";
export const RUN_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
export const WORKSPACE_ID = "99999999-8888-7777-6666-555555555555";
export const HOME_WS_ID = "00000000-0000-0000-0000-000000000001";

export async function* makeSseEvents(
  events: SseEvent[],
): AsyncGenerator<SseEvent, void, unknown> {
  for (const ev of events) {
    yield ev;
  }
}

export async function* makeSseEventsFromFixture(
  items: Array<{ event: string; data: unknown }>,
): AsyncGenerator<SseEvent, void, unknown> {
  for (const item of items) {
    yield {
      event: item.event,
      data:
        typeof item.data === "string" ? item.data : JSON.stringify(item.data),
    };
  }
}

export function makeCompletedTurnSseEvents(params: {
  threadId?: string;
  runId?: string;
  turnIndex?: number;
  content: string;
}): AsyncGenerator<SseEvent, void, unknown> {
  const attachedTemplate = loadFixtureKey<
    Array<{ event: string; data: Record<string, unknown> }>
  >("conflict_and_sse_events.json", "sse_stream_existing_thread");
  const threadId = params.threadId ?? THREAD_ID;
  const runId = params.runId ?? RUN_ID;
  const turnIndex = params.turnIndex ?? 1;
  return makeSseEventsFromFixture(
    attachedTemplate.map((item) => {
      if (
        item.event === "metadata" ||
        item.event === "turn_start" ||
        item.event === "run_end"
      ) {
        return {
          event: item.event,
          data: {
            ...item.data,
            thread_id: threadId,
            run_id: runId,
            turn_index: turnIndex,
          },
        };
      }
      if (item.event === "message_chunk") {
        return {
          event: item.event,
          data: {
            ...item.data,
            content: params.content,
          },
        };
      }
      return item;
    }),
  );
}

export async function* makeAbortableOpenWatchSse(
  signal?: AbortSignal,
): AsyncGenerator<SseEvent, void, unknown> {
  if (signal?.aborted) {
    return;
  }
  await new Promise<void>((resolveWait) => {
    if (!signal) {
      resolveWait();
      return;
    }
    signal.addEventListener("abort", () => resolveWait(), { once: true });
  });
}

export type MockBackend = BackendClient &
  Required<
    Pick<
      BackendClient,
      | "setGatewayEpoch"
      | "setOnStaleGatewayEpoch"
      | "authorizeDataTaskNotificationPlan"
      | "authorizeAutomationNotificationPlan"
      | "authorizeFailureNoticePlan"
      | "downloadDataTaskRunArtifact"
      | "mintActionToken"
      | "bindActionTokenCard"
      | "consumeActionToken"
      | "ackInterruptResume"
    >
  > & {
    readonly progressUpdates: I7InboundProgressRequest[];
    readonly deliveryClaims: I6AuthorizeAndClaimRequest[];
    readonly deliveryUpdates: I7DeliveriesProgressRequest[];
    readonly appendCalls: Array<{
      userId: string;
      threadId: string;
      payload: ThreadMessageDispatchPayload;
      headers?: Record<string, string>;
    }>;
    readonly createCalls: Array<{
      userId: string;
      payload: ThreadMessageDispatchPayload;
    }>;
    readonly retryCalls: Array<{
      userId: string;
      threadId: string;
      payload: ThreadRetryPayload;
    }>;
  };

export function createMockBackend(): MockBackend {
  const defaultState = loadFixtureKey<I4StateResponse>(
    "i4_state.json",
    "default_state",
  );
  const defaultI1Resolved = loadFixtureKey<I1RegisterAndResolveResponse>(
    "i1_register_and_resolve.json",
    "default_resolved",
  );
  const defaultI2BindSuccess = loadFixtureKey<I2BindCodeConsumeResponse>(
    "i2_bind_code_consume.json",
    "bind_success",
  );
  const defaultI3WsList = loadFixtureKey<I3SessionCommandResponse>(
    "i3_session_command.json",
    "workspace_list",
  );
  const defaultI3WsSwitch = loadFixtureKey<I3SessionCommandResponse>(
    "i3_session_command.json",
    "workspace_switch_dm",
  );
  const defaultI3NewSession = loadFixtureKey<I3SessionCommandResponse>(
    "i3_session_command.json",
    "new_session",
  );
  const defaultI3StopSession = loadFixtureKey<I3SessionCommandResponse>(
    "i3_session_command.json",
    "stop_session",
  );
  const defaultI5PutSuccess = loadFixtureKey<
    NonNullable<I5SettingsPutResult["data"]>
  >("i5_settings_put.json", "put_success");
  const defaultI6Claimed = loadFixtureKey<I6AuthorizeAndClaimResponse>(
    "i6_authorize_and_claim.json",
    "claimed_feishu_dm",
  );
  const defaultI6AlreadyCompletedSent =
    loadFixtureKey<I6AuthorizeAndClaimResponse>(
      "i6_authorize_and_claim.json",
      "already_completed_sent",
    );
  const defaultI6AlreadyCompletedPartial =
    loadFixtureKey<I6AuthorizeAndClaimResponse>(
      "i6_authorize_and_claim.json",
      "already_completed_partial",
    );
  const defaultI7DeliverySent = loadFixtureKey<I7DeliveriesProgressResponse>(
    "i7_progress_and_reconcile.json",
    "delivery_progress_sent",
  );
  const defaultI7InboundProgress = loadFixtureKey<I7InboundProgressResponse>(
    "i7_progress_and_reconcile.json",
    "inbound_progress_default",
  );
  const defaultI7ReconcileConsumed = loadFixtureKey<I7SteersReconcileResponse>(
    "i7_progress_and_reconcile.json",
    "reconcile_consumed",
  );
  const defaultI8Register = loadFixtureKey<I8AutomationRunStartResponse>(
    "i8_automation_runs.json",
    "register_dm",
  );
  const defaultI8FinishClaim = loadFixtureKey<I8AutomationRunFinishResponse>(
    "i8_automation_runs.json",
    "finish_claim_finishing",
  );
  const defaultReplaySinglePage = loadFixtureKey<
    Array<{ event: string; data: Record<string, unknown> }>
  >("replay_events.json", "default_single_page");
  const defaultStatusIdle = loadFixtureKey<ThreadStatusInfo>(
    "status_liveness_wakeups_watch.json",
    "status_full_idle",
  );
  const defaultStatusInterrupted = loadFixtureKey<ThreadStatusInfo>(
    "status_liveness_wakeups_watch.json",
    "status_full_interrupted",
  );
  const defaultLivenessCompletedRun = loadFixtureKey<{
    runs: DispatchLivenessRunInfo[];
  }>("status_liveness_wakeups_watch.json", "dispatches_liveness_completed")
    .runs[0]!;

  const registerAndResolveInbound = vi.fn(
    async (
      req: I1RegisterAndResolveRequest,
    ): Promise<I1RegisterAndResolveResponse> => ({
      ...structuredClone(defaultI1Resolved),
      request_key: req.request_key,
      raw_payload: req.raw_payload ?? {},
    }),
  );

  const discordDeliveryMemory = new Map<
    string,
    { thread: string | null; phase: "before_body" | "dispatching" | null }
  >();

  function rememberDiscordProgress(req: I7DeliveriesProgressRequest): {
    thread: string | null;
    phase: "before_body" | "dispatching" | null;
  } {
    const prev = discordDeliveryMemory.get(req.delivery_key) ?? {
      thread: null,
      phase: null,
    };
    let thread = prev.thread;
    let phase = prev.phase;
    const requestedThread =
      typeof req.confirmed_thread_address === "string"
        ? req.confirmed_thread_address.trim()
        : "";
    if (requestedThread && !thread) {
      thread = requestedThread;
      if (phase === null) phase = "before_body";
    }
    if (req.discord_body_phase === "dispatching") {
      phase = "dispatching";
    } else if (req.discord_body_phase === "before_body" && phase !== "dispatching") {
      phase = "before_body";
    }
    const next = { thread, phase };
    discordDeliveryMemory.set(req.delivery_key, next);
    return next;
  }

  const authorizeAndClaimDelivery = vi.fn(
    async (
      req: I6AuthorizeAndClaimRequest,
    ): Promise<I6AuthorizeAndClaimResponse> => {
      const matchedDiscordSource = (() => {
        if (req.inbound_message_id) {
          const foundIn = [...registerAndResolveInbound.mock.calls]
            .map(([inReq]) => inReq)
            .reverse()
            .find(
              (inReq) =>
                inReq.message_id === req.inbound_message_id &&
                (!req.platform || inReq.platform === req.platform),
            );
          if (foundIn && foundIn.platform === "discord") {
            return {
              platform: foundIn.platform,
              targetAddress: foundIn.chat_address,
              threadScopeKey: foundIn.thread_scope_key,
            };
          }
        }
        if (req.run_id || req.thread_id) {
          for (const [inReq] of [...registerAndResolveInbound.mock.calls].reverse()) {
            if (inReq.platform !== "discord") continue;
            if (req.platform && inReq.platform !== req.platform) continue;
            const progForMsg = [...updateInboundProgress.mock.calls]
              .map(([u]) => u)
              .reverse()
              .find(
                (u) =>
                  u.platform === inReq.platform &&
                  u.message_id === inReq.message_id &&
                  (u.run_id || u.thread_id),
              );
            const effRunId = progForMsg?.run_id ?? RUN_ID;
            const effThreadId = progForMsg?.thread_id ?? THREAD_ID;
            if (
              (!req.run_id || req.run_id === effRunId) &&
              (!req.thread_id || req.thread_id === effThreadId)
            ) {
              return {
                platform: inReq.platform,
                targetAddress: inReq.chat_address,
                threadScopeKey: inReq.thread_scope_key,
              };
            }
          }
          for (const [upd] of [...updateInboundProgress.mock.calls].reverse()) {
            const tw = upd.thread_watch;
            if (
              tw &&
              tw.platform === "discord" &&
              (!req.thread_id || tw.thread_id === req.thread_id)
            ) {
              return {
                platform: tw.platform,
                targetAddress: tw.target_address,
                threadScopeKey: tw.scope_key,
              };
            }
            const bg = upd.background_run;
            if (
              bg &&
              bg.platform === "discord" &&
              (!req.run_id || bg.run_id === req.run_id) &&
              (!req.thread_id || bg.thread_id === req.thread_id)
            ) {
              const matchingW = [...updateInboundProgress.mock.calls]
                .map(([u]) => u.thread_watch)
                .reverse()
                .find((w) => w && w.thread_id === bg.thread_id);
              const matchingIn = [...registerAndResolveInbound.mock.calls]
                .map(([inReq]) => inReq)
                .reverse()
                .find((inReq) => inReq.platform === "discord");
              return {
                platform: bg.platform,
                targetAddress: bg.target_address,
                threadScopeKey:
                  matchingW?.scope_key ??
                  matchingIn?.thread_scope_key ??
                  bg.target_address,
              };
            }
          }
        }
        return null;
      })();

      const plat = (
        req.platform ??
        req.target?.split(":")[0] ??
        matchedDiscordSource?.platform ??
        "feishu"
      ).toLowerCase();
      const targetAddr =
        req.target ?? matchedDiscordSource?.targetAddress ?? `${plat}:@me`;
      const isCurrent =
        !req.target ||
        targetAddr === "feishu:@me" ||
        (matchedDiscordSource !== null &&
          targetAddr === matchedDiscordSource.targetAddress);
      const resolvedThreadScopeKey =
        isCurrent && matchedDiscordSource?.threadScopeKey
          ? matchedDiscordSource.threadScopeKey
          : null;
      const lastUpdate = [...updateDeliveryProgress.mock.calls]
        .map(([u]) => u)
        .reverse()
        .find(
          (u) => u.delivery_key === req.delivery_key && u.status !== undefined,
        );
      const remembered = discordDeliveryMemory.get(req.delivery_key) ?? {
        thread: null,
        phase: null,
      };
      const storedThread = remembered.thread;
      if (
        lastUpdate?.status === "unknown" &&
        !(storedThread && remembered.phase === "before_body")
      ) {
        return {
          claim_status: "in_flight_or_unknown",
          status: "unknown",
          code: "in_flight",
          message:
            "An earlier attempt of this same call is still delivering it.",
          platform: plat,
          target_address: targetAddr,
          confirmed_thread_address: storedThread,
          discord_body_phase: remembered.phase,
          thread_scope_key: resolvedThreadScopeKey,
          is_current: isCurrent,
        };
      }
      if (lastUpdate?.status === "partial") {
        return {
          ...structuredClone(defaultI6AlreadyCompletedPartial),
          platform: plat,
          target_address: targetAddr,
          thread_scope_key: resolvedThreadScopeKey,
          is_current: isCurrent,
          ...(lastUpdate.first_response_json
            ? {
                first_response_json: structuredClone(
                  lastUpdate.first_response_json,
                ),
              }
            : {}),
        };
      }
      const prevClaimForKey = [...authorizeAndClaimDelivery.mock.calls]
        .slice(0, -1)
        .map(([c]) => c)
        .reverse()
        .find((c) => c.delivery_key === req.delivery_key);
      if (
        lastUpdate?.status === "sent" &&
        (req.delivery_key.startsWith("notice:partial:") ||
          req.delivery_key.startsWith("notice:model_fallback:") ||
          req.delivery_key.endsWith(":command") ||
          req.delivery_key.endsWith(":merged_forward_unsupported") ||
          (req.delivery_key.startsWith("fallback:") &&
            prevClaimForKey &&
            (req.inbound_message_id ?? null) ===
              (prevClaimForKey.inbound_message_id ?? null) &&
            (req.inbound_message_id ? true : req.run_id !== RUN_ID)))
      ) {
        return {
          ...structuredClone(defaultI6AlreadyCompletedSent),
          platform: plat,
          target_address: targetAddr,
          thread_scope_key: resolvedThreadScopeKey,
          is_current: isCurrent,
          ...(lastUpdate.first_response_json
            ? {
                first_response_json: structuredClone(
                  lastUpdate.first_response_json,
                ),
              }
            : {}),
        };
      }
      const platformIdentityMap: Record<string, string> = {
        feishu: "ou_alice",
        discord: "dc_alice",
        weixin: "wx_alice",
      };
      const recipientId =
        targetAddr.endsWith(":@me") || !targetAddr.includes(":")
          ? (platformIdentityMap[plat] ?? "ou_alice")
          : (targetAddr.split(":", 2)[1]?.split("/").at(-1) ??
            platformIdentityMap[plat] ??
            "ou_alice");
      return {
        ...structuredClone(defaultI6Claimed),
        recipient_id: recipientId,
        platform: plat,
        target_address: targetAddr,
        confirmed_thread_address: storedThread,
        discord_body_phase: remembered.phase,
        thread_scope_key: resolvedThreadScopeKey,
        is_current: isCurrent,
        delivery_attempt: 1,
        weixin_account_id:
          plat === "weixin"
            ? "00000000-0000-4000-8000-000000000001"
            : null,
        weixin_bot_id: plat === "weixin" ? "bot_1" : null,
        weixin_bot_generation: plat === "weixin" ? 1 : null,
        weixin_context_token: plat === "weixin" ? "ctx_tok_123" : null,
        weixin_context_token_version: plat === "weixin" ? 1 : null,
      };
    },
  );

  const updateDeliveryProgress = vi.fn(
    async (
      req: I7DeliveriesProgressRequest,
      _options?: { platform?: string | null },
    ): Promise<I7DeliveriesProgressResponse> => ({
      ...structuredClone(defaultI7DeliverySent),
      ok: true,
      delivery_key: req.delivery_key,
      status: req.status ?? "in_flight",
      outcome: req.outcome ?? req.status ?? null,
      sent_chunks: req.sent_chunks ?? 0,
      total_chunks: req.total_chunks ?? 0,
      platform_message_ids: req.platform_message_ids ?? [],
      files_status: req.files_status ?? [],
      sent_to_current_count:
        req.status === "sent" || req.status === "partial" ? 1 : 0,
      ...(() => {
        const remembered = rememberDiscordProgress(req);
        return {
          confirmed_thread_address: remembered.thread,
          discord_body_phase: remembered.phase,
        };
      })(),
    }),
  );

  const updateInboundProgress = vi.fn(
    async (
      req: I7InboundProgressRequest,
    ): Promise<I7InboundProgressResponse> => {
      const effectiveRunId = req.run_id ?? req.background_run?.run_id ?? RUN_ID;
      const fbKey = `fallback:${effectiveRunId}`;
      const lastFbUpdate = [...updateDeliveryProgress.mock.calls]
        .map(([u]) => u)
        .reverse()
        .find((u) => u.delivery_key === fbKey && u.status !== undefined);
      const lastFbClaim = [...authorizeAndClaimDelivery.mock.calls]
        .map(([c]) => c)
        .reverse()
        .find((c) => c.delivery_key === fbKey);
      const hasCompletedCurrentFallback =
        lastFbUpdate?.status === "partial" ||
        (lastFbUpdate?.status === "sent" &&
          lastFbClaim &&
          (req.message_id ?? null) ===
            (lastFbClaim.inbound_message_id ?? null) &&
          (req.message_id ? true : effectiveRunId !== RUN_ID));
      const hasCompletedDiscordCurrentSend = [
        ...authorizeAndClaimDelivery.mock.calls,
      ].some(([c]) => {
        if (
          c.kind !== "agent_send" ||
          c.run_id !== effectiveRunId ||
          !c.has_non_empty_text ||
          c.target ||
          c.platform !== "discord"
        ) {
          return false;
        }
        const upd = [...updateDeliveryProgress.mock.calls]
          .map(([u]) => u)
          .reverse()
          .find(
            (u) => u.delivery_key === c.delivery_key && u.status !== undefined,
          );
        return upd?.status === "sent" || upd?.status === "partial";
      });
      return {
        ...structuredClone(defaultI7InboundProgress),
        run_id: effectiveRunId,
        sent_to_current_count:
          hasCompletedCurrentFallback || hasCompletedDiscordCurrentSend ? 1 : 0,
      };
    },
  );

  const defaultSseAttached = loadFixtureKey<
    Array<{ event: string; data: Record<string, unknown> }>
  >("conflict_and_sse_events.json", "sse_stream_attached");

  const createThreadMessages = vi.fn(
    async (
      _userId: string,
      _payload: ThreadMessageDispatchPayload,
    ): Promise<SseOrErrorResponse> => ({
      status: 200,
      isSse: true,
      events: makeCompletedTurnSseEvents({
        threadId: THREAD_ID,
        runId: RUN_ID,
        turnIndex: 0,
        content: "Hello from new thread!",
      }),
    }),
  );

  const appendThreadMessages = vi.fn(
    async (
      _userId: string,
      threadId: string,
      _payload: ThreadMessageDispatchPayload,
      _options?: { headers?: Record<string, string> },
    ): Promise<SseOrErrorResponse> => ({
      status: 200,
      isSse: true,
      events: makeCompletedTurnSseEvents({
        threadId,
        runId: RUN_ID,
        turnIndex: 1,
        content: "Assistant reply on existing thread.",
      }),
    }),
  );

  const retryThreadTurn = vi.fn(
    async (
      _userId: string,
      threadId: string,
      _payload: ThreadRetryPayload,
    ): Promise<SseOrErrorResponse> => ({
      status: 200,
      isSse: true,
      events: makeCompletedTurnSseEvents({
        threadId,
        runId: RUN_ID,
        turnIndex: 1,
        content: "Retried failed turn!",
      }),
    }),
  );

  const getThreadStatus = vi.fn(
    async (_userId: string, threadId: string): Promise<ThreadStatusInfo> => {
      // Check if an interrupt is currently active on `threadId` from the latest `I-1` or `I-7` call
      let activeInterrupt = null;
      const lastResolveRes = registerAndResolveInbound.mock.results.at(-1);
      if (lastResolveRes && lastResolveRes.type === "return") {
        try {
          const val =
            (await lastResolveRes.value) as I1RegisterAndResolveResponse;
          if (val?.pending_interrupt?.thread_id === threadId) {
            activeInterrupt = val.pending_interrupt;
          }
        } catch {
          // ignore
        }
      }
      for (const [upd] of updateInboundProgress.mock.calls) {
        if (upd.session_interrupt_update) {
          if (upd.session_interrupt_update.pending_interrupt === null) {
            activeInterrupt = null;
          } else if (
            upd.session_interrupt_update.pending_interrupt.thread_id ===
            threadId
          ) {
            activeInterrupt = upd.session_interrupt_update.pending_interrupt;
          }
        }
      }

      if (activeInterrupt) {
        return {
          ...structuredClone(defaultStatusInterrupted),
          run_id: activeInterrupt.run_id,
          latest_turn_index: activeInterrupt.turn_index ?? 1,
          turn_index: activeInterrupt.turn_index ?? 1,
        };
      }

      return {
        ...structuredClone(defaultStatusIdle),
        run_id: RUN_ID,
        latest_turn_index: 1,
        turn_index: 1,
      };
    },
  );

  let currentGatewayEpoch: number | null = null;
  let staleEpochHandler: ((err: import("../src/gateway-lease.js").StaleGatewayEpochError) => void) | null = null;

  const mock: MockBackend = {
    setGatewayEpoch: vi.fn((epoch: number | null) => {
      currentGatewayEpoch = epoch;
    }),
    getGatewayEpoch: vi.fn(() => currentGatewayEpoch),
    setOnStaleGatewayEpoch: vi.fn((handler) => {
      staleEpochHandler = handler;
      void staleEpochHandler;
    }),

    acquireGatewayLease: vi.fn(
      async (
        req: GatewayLeaseAcquireRequest,
      ): Promise<GatewayLeaseAcquireResponse> => ({
        granted: true,
        epoch: 1,
        expires_at: new Date(Date.now() + req.ttl_seconds * 1000).toISOString(),
      }),
    ),

    heartbeatGatewayLease: vi.fn(
      async (
        req: GatewayLeaseHeartbeatRequest,
      ): Promise<GatewayLeaseHeartbeatResponse> => ({
        ok: true,
        epoch: req.epoch,
        expires_at: new Date(Date.now() + req.ttl_seconds * 1000).toISOString(),
      }),
    ),

    releaseGatewayLease: vi.fn(
      async (
        _req: GatewayLeaseReleaseRequest,
      ): Promise<GatewayLeaseReleaseResponse> => ({
        ok: true,
        released: true,
      }),
    ),

    get progressUpdates() {
      return updateInboundProgress.mock.calls.map(([req]) => req);
    },
    get deliveryClaims() {
      return authorizeAndClaimDelivery.mock.calls.map(([req]) => req);
    },
    get deliveryUpdates() {
      return updateDeliveryProgress.mock.calls.map(([req]) => req);
    },
    get appendCalls() {
      return appendThreadMessages.mock.calls.map(
        ([userId, threadId, payload, options]) => ({
          userId,
          threadId,
          payload,
          ...(options?.headers ? { headers: options.headers } : {}),
        }),
      );
    },
    get createCalls() {
      return createThreadMessages.mock.calls.map(([userId, payload]) => ({
        userId,
        payload,
      }));
    },
    get retryCalls() {
      return retryThreadTurn.mock.calls.map(([userId, threadId, payload]) => ({
        userId,
        threadId,
        payload,
      }));
    },

    registerAndResolveInbound,

    consumeBindCode: vi.fn(
      async (
        _req: I2BindCodeConsumeRequest,
      ): Promise<I2BindCodeConsumeResponse> =>
        structuredClone(defaultI2BindSuccess),
    ),

    sessionCommand: vi.fn(
      async (
        req: I3SessionCommandRequest,
      ): Promise<I3SessionCommandResponse> => {
        if (
          req.native_interaction &&
          (req.native_ack_status === "unknown" ||
            req.native_ack_status === "failed")
        ) {
          return {
            ok: false,
            allowed: true,
            duplicate: false,
            not_executed: true,
            command_effect_status: "done",
            command_reply_pending: false,
          };
        }
        if (req.cmd === "stop") {
          return structuredClone(defaultI3StopSession);
        }
        if (req.cmd === "workspace_list") {
          return structuredClone(defaultI3WsList);
        }
        if (req.cmd === "workspace_switch") {
          const isExplicitName =
            req.target_kind === "shortcut_name" ||
            req.target_kind === "exact_name";
          if (
            req.target_kind === "home" ||
            (!isExplicitName &&
              (req.workspace_query?.toLowerCase() === "home" ||
                req.workspace_query?.toLowerCase() === "main"))
          ) {
            return {
              ...structuredClone(defaultI3WsSwitch),
              workspace_id: HOME_WS_ID,
              home_workspace_id: HOME_WS_ID,
              is_home: true,
              workspace_name: "Chief of Staff",
              override_workspace_id: null,
            };
          }
          return {
            ...structuredClone(defaultI3WsSwitch),
            is_home: false,
            home_workspace_id: HOME_WS_ID,
            ...(req.workspace_id ? { workspace_id: req.workspace_id } : {}),
            ...(req.workspace_query
              ? { workspace_name: req.workspace_query }
              : {}),
          };
        }
        if (req.cmd === "new") {
          return structuredClone(defaultI3NewSession);
        }
        return {
          ...structuredClone(defaultI3WsList),
          ...structuredClone(defaultI3WsSwitch),
          ...structuredClone(defaultI3NewSession),
          workspaces: structuredClone(defaultI3WsList.workspaces),
        };
      },
    ),

    getChannelState: vi.fn(
      async (): Promise<I4StateResponse> => structuredClone(defaultState),
    ),

    putChannelSettings: vi.fn(
      async (req: I5SettingsPutRequest): Promise<I5SettingsPutResult> => ({
        status: 200,
        data: {
          ...structuredClone(defaultI5PutSuccess),
          settings: req.settings ?? defaultState.settings.apps,
          address: req.automation_output_update?.address ?? null,
          name: req.automation_output_update?.address ?? null,
        },
      }),
    ),

    authorizeAndClaimDelivery,
    updateDeliveryProgress,
    updateInboundProgress,

    reconcileSteer: vi.fn(
      async (
        _req: I7SteersReconcileRequest,
      ): Promise<I7SteersReconcileResponse> =>
        structuredClone(defaultI7ReconcileConsumed),
    ),

    recoverState: vi.fn(
      async (): Promise<I7RecoverResponse> => ({
        mode: "startup",
        inbound_events: [],
        background_runs: [],
        thread_watches: [],
        automation_runs: [],
      }),
    ),

    startAutomationRun: vi.fn(
      async (
        req: I8AutomationRunStartRequest,
      ): Promise<I8AutomationRunStartResponse> => ({
        targets: req.entries.map((entry) => ({
          ...structuredClone(defaultI8Register.targets[0]!),
          entry,
          address: entry.includes(":") ? entry : `${entry}:@me`,
        })),
      }),
    ),

    finishAutomationRun: vi.fn(
      async (
        executionId: string,
        req: I8AutomationRunFinishRequest,
      ): Promise<{
        status: number;
        data: I8AutomationRunFinishResponse | null;
      }> => ({
        status: 200,
        data: {
          ...structuredClone(defaultI8FinishClaim),
          execution_id: executionId,
          status: req.mark_finished ? "finished" : "finishing",
          thread_id: req.thread_id ?? THREAD_ID,
          finish_status: req.status ?? "completed",
          final_text: req.final_text ?? null,
          targets: req.targets ?? structuredClone(defaultI8FinishClaim.targets),
        },
      }),
    ),

    reconcileWeixinAccounts: vi.fn(
      async (
        sinceRevision?: number | null,
      ): Promise<WeixinAccountsReconcileResponse> => ({
        changed: sinceRevision !== 1,
        enabled: true,
        allow_external: false,
        max_concurrent_accounts: 50,
        accounts_revision: 1,
        accounts: [],
      }),
    ),

    getWeixinAccountDetail: vi.fn(
      async (accountId: string): Promise<WeixinAccountDetailResponse> => ({
        account_id: accountId,
        user_id: USER_ID,
        ilink_bot_id: "bot_1",
        ilink_user_id: "wx_alice",
        bot_token: "bot_token_mock",
        base_url: "https://ilinkai.weixin.qq.com",
        cdn_base_url: "https://novac2c.cdn.weixin.qq.com/c2c",
        bot_generation: 1,
        status: "active",
        weixin_context_token: "ctx_tok_123",
        weixin_context_token_version: 1,
      }),
    ),

    updateWeixinAccountCursor: vi.fn(
      async (
        _accountId: string,
        req: WeixinAccountCursorUpdateRequest,
      ): Promise<WeixinAccountCursorUpdateResponse> => ({
        ok: true,
        updated: true,
        bot_generation: req.expected_bot_generation,
        get_updates_buf: req.get_updates_buf,
        status: "active",
      }),
    ),

    updateWeixinAccountStatus: vi.fn(
      async (
        _accountId: string,
        _req: WeixinAccountStatusUpdateRequest,
      ): Promise<WeixinAccountStatusUpdateResponse> => ({
        ok: true,
        updated: true,
        accounts_revision: 2,
      }),
    ),

    getWeixinLoginSession: vi.fn(
      async (sessionKey: string): Promise<WeixinLoginSessionGetResponse> => ({
        session_key: sessionKey,
        user_id: USER_ID,
        login_version: 2,
        expected_bot_generation: 0,
        status: "wait",
        qrcode: "qr_token_default",
        qrcode_img_content: "https://ilinkai.weixin.qq.com/qr/default",
        redirect_base_url: "https://ilinkai.weixin.qq.com",
        expires_at: new Date(Date.now() + 5 * 60_000).toISOString(),
      }),
    ),

    patchWeixinLoginSession: vi.fn(
      async (
        sessionKey: string,
        req: WeixinLoginSessionPatchRequest,
      ): Promise<WeixinLoginSessionPatchResponse> => ({
        ok: true,
        revoked: false,
        session_key: sessionKey,
        status: req.action === "confirm" ? "confirmed" : (req.status ?? "wait"),
        login_version: (req.expected_login_version ?? 1) + 1,
        expires_at: new Date(Date.now() + 5 * 60_000).toISOString(),
        ...(req.action === "confirm"
          ? {
              account_id: "00000000-0000-4000-8000-000000000001",
              account_status: "active",
              ilink_bot_id: req.ilink_bot_id ?? "bot_1",
              ilink_user_id: req.ilink_user_id ?? "wx_alice",
              ilink_username: req.ilink_username ?? "Alice",
              connected: true,
              already_connected: false,
              bot_generation: (req.expected_bot_generation ?? 0) + 1,
              accounts_revision: 2,
            }
          : {}),
      }),
    ),

    preflightWeixinSend: vi.fn(
      async (
        _deliveryKey: string,
        req: WeixinPreflightSendRequest,
      ): Promise<WeixinPreflightSendResponse> => ({
        authorized: true,
        decision: "allow",
        retryable: false,
        chunk_index: req.chunk_index,
        account_id: "00000000-0000-4000-8000-000000000001",
        ilink_bot_id: "bot_1",
        bot_generation: 1,
        bot_token: "bot_token_mock",
        base_url: "https://ilinkai.weixin.qq.com",
        cdn_base_url: "https://novac2c.cdn.weixin.qq.com/c2c",
        recipient_id: "wx_alice",
        weixin_context_token: "ctx_tok_123",
        weixin_context_token_version: 1,
      }),
    ),

    createThreadMessages,
    appendThreadMessages,
    retryThreadTurn,

    cancelThreadTurn: vi.fn(async () => ({ status: 200 })),

    streamThreadMessages: vi.fn(
      async (): Promise<SseOrErrorResponse> => ({
        status: 200,
        isSse: true,
        events: makeSseEventsFromFixture(defaultSseAttached),
      }),
    ),

    replayThreadMessages: vi.fn(
      async (): Promise<SseOrErrorResponse> => ({
        status: 200,
        isSse: true,
        events: makeSseEventsFromFixture(defaultReplaySinglePage),
      }),
    ),

    watchThread: vi.fn(
      async (
        _userId: string,
        _threadId: string,
        signal?: AbortSignal,
      ): Promise<SseOrErrorResponse> => ({
        status: 200,
        isSse: true,
        events: makeAbortableOpenWatchSse(signal),
      }),
    ),

    getDispatchesLiveness: vi.fn(
      async (
        _userId: string,
        runIds: string[],
      ): Promise<Record<string, DispatchLivenessRunInfo>> =>
        Object.fromEntries(
          runIds.map((id) => [
            id,
            {
              ...structuredClone(defaultLivenessCompletedRun),
              run_id: id,
            },
          ]),
        ),
    ),

    getThreadStatus,

    getThreadWakeups: vi.fn(async () => []),

    ensureHomeWorkspace: vi.fn(async () => ({
      workspace_id: HOME_WS_ID,
      status: "running",
    })),

    startWorkspace: vi.fn(async () => ({ status: "running" })),

    uploadWorkspaceFile: vi.fn(async () => undefined),

    downloadWorkspaceFile: vi.fn(async () => ({
      content: Buffer.from("PDF_REPORT_CONTENT", "utf8"),
      mimeType: "application/pdf",
    })),

    authorizeDataTaskNotificationPlan: vi.fn(async () => ({
      authorized: false,
      status: "failed" as const,
      code: "run_not_found",
      message: "Run not configured in mock backend",
    })),

    authorizeAutomationNotificationPlan: vi.fn(async () => ({
      authorized: false,
      status: "failed" as const,
      code: "delivery_not_found",
      message: "Delivery not configured in mock backend",
    })),

    authorizeFailureNoticePlan: vi.fn(async () => ({
      authorized: false,
      status: "failed" as const,
      code: "claim_expired_or_superseded",
      message: "Failure notice plan not configured in mock backend",
    })),

    downloadDataTaskRunArtifact: vi.fn(async () => ({
      content: Buffer.from("\x89PNG\r\n\x1a\n", "binary"),
      mimeType: "image/png",
      filename: "chart.png",
      sha256Header: null,
    })),

    mintActionToken: vi.fn(
      async (req: ActionTokenMintRequest): Promise<ActionTokenMintResponse> => ({
        ok: true,
        interactive_enabled: true,
        effective_tier: "L3",
        risk_tier: "L3",
        action_type:
          typeof req.prompt_summary?.action_type === "string"
            ? req.prompt_summary.action_type
            : "approval",
        reason: "default_mock_l3",
        token: null,
      }),
    ),

    bindActionTokenCard: vi.fn(
      async (
        req: ActionTokenBindCardRequest,
      ): Promise<ActionTokenBindCardResponse> => ({
        ok: true,
        idempotent: false,
        abort_card_send: false,
        bind_status:
          req.phase === "prepare_send"
            ? "send_in_flight"
            : req.phase === "confirm_bound"
              ? "bound"
              : req.phase,
        token_hash: req.token_hash ?? "mock_token_hash",
      }),
    ),

    consumeActionToken: vi.fn(
      async (
        req: ActionTokenConsumeRequest,
      ): Promise<ActionTokenConsumeResponse> => ({
        ok: true,
        idempotent_replay: false,
        outcome: "claimed",
        can_patch_terminal: false,
        patch_ack_mode: null,
        claim_id: "claim-mock-1",
        request_key: "00000000-0000-5000-8000-000000000001",
        thread_id: THREAD_ID,
        run_id: RUN_ID,
        interrupt_id: "int_mock_1",
        resume_payload: {
          hitl_response: {
            int_mock_1: {
              decisions: [{ type: req.decision === "approve" ? "approve" : "reject" }],
            },
          },
        },
        token_hash: "mock_token_hash",
      }),
    ),

    ackInterruptResume: vi.fn(
      async (
        _req: InterruptResumeAckRequest,
      ): Promise<InterruptResumeAckResponse> => ({
        ok: true,
        acked: true,
        delivery_settled: true,
      }),
    ),
  };

  return mock;
}

export interface FakeSentApprovalCardRecord extends SendApprovalCardOptions {
  messageId: string;
  channelId?: string | null;
}

export interface FakePatchedApprovalCardRecord extends PatchApprovalCardTerminalOptions {
  patchStatus: PatchApprovalCardTerminalResult["patchStatus"];
}

/**
 * Test-only subclass adding interactive approval card hooks without modifying
 * the production-exported `FakeChannelAdapter`.
 */
export class ApprovalFakeChannelAdapter extends FakeChannelAdapter {
  readonly sentApprovalCards: FakeSentApprovalCardRecord[] = [];
  readonly patchedApprovalCards: FakePatchedApprovalCardRecord[] = [];

  private approvalCardCounter = 0;
  private approvalResumeClaimedHandler:
    | ((claim: ApprovalResumeClaimEvent) => Promise<void>)
    | null = null;
  private sendApprovalCardBehavior:
    | ((
        options: SendApprovalCardOptions,
      ) => Promise<SendApprovalCardResult> | SendApprovalCardResult)
    | null = null;
  private patchApprovalCardBehavior:
    | ((
        options: PatchApprovalCardTerminalOptions,
      ) => Promise<PatchApprovalCardTerminalResult> | PatchApprovalCardTerminalResult)
    | null = null;

  sendApprovalCard = async (
    cardOpts: SendApprovalCardOptions,
  ): Promise<SendApprovalCardResult> => {
    if (this.sendApprovalCardBehavior) {
      const res = await this.sendApprovalCardBehavior(cardOpts);
      this.sentApprovalCards.push({
        ...cardOpts,
        messageId: res.messageId,
        channelId: res.channelId ?? null,
      });
      return res;
    }
    this.approvalCardCounter += 1;
    const messageId = `${this.platform}_apv_card_${this.approvalCardCounter}`;
    const p2pChatId =
      typeof cardOpts.mintData?.p2p_chat_id === "string"
        ? cardOpts.mintData.p2p_chat_id
        : null;
    const channelId = p2pChatId ?? `oc_${this.platform}_dm_${this.approvalCardCounter}`;
    this.sentApprovalCards.push({ ...cardOpts, messageId, channelId });
    return {
      messageId,
      channelId,
      resolvedAddress: cardOpts.targetAddress,
    };
  };

  patchApprovalCardTerminal = async (
    patchOpts: PatchApprovalCardTerminalOptions,
  ): Promise<PatchApprovalCardTerminalResult> => {
    const res = this.patchApprovalCardBehavior
      ? await this.patchApprovalCardBehavior(patchOpts)
      : { patchStatus: "patched" as const };
    this.patchedApprovalCards.push({
      ...patchOpts,
      patchStatus: res.patchStatus,
    });
    return res;
  };

  onApprovalResumeClaimed(
    handler: (claim: ApprovalResumeClaimEvent) => Promise<void>,
  ): void {
    this.approvalResumeClaimedHandler = handler;
  }

  async emitApprovalResumeClaimed(
    claim: ApprovalResumeClaimEvent,
  ): Promise<void> {
    if (!this.approvalResumeClaimedHandler) {
      throw new Error(
        `No approval resume handler registered on ApprovalFakeChannelAdapter(${this.platform})`,
      );
    }
    await this.approvalResumeClaimedHandler(claim);
  }

  setSendApprovalCardBehavior(
    fn:
      | ((
          options: SendApprovalCardOptions,
        ) => Promise<SendApprovalCardResult> | SendApprovalCardResult)
      | null,
  ): void {
    this.sendApprovalCardBehavior = fn;
  }

  setPatchApprovalCardBehavior(
    fn:
      | ((
          options: PatchApprovalCardTerminalOptions,
        ) => Promise<PatchApprovalCardTerminalResult> | PatchApprovalCardTerminalResult)
      | null,
  ): void {
    this.patchApprovalCardBehavior = fn;
  }
}

export interface TestHarness {
  tempDir: string;
  config: GatewayConfig;
  backend: MockBackend;
  feishuAdapter: ApprovalFakeChannelAdapter;
  discordAdapter: FakeChannelAdapter;
  weixinAdapter: FakeChannelAdapter;
  adapters: Map<ChannelPlatform, FakeChannelAdapter>;
  app: GatewayApp;
  cleanup(): Promise<void>;
}

export function createTestHarness(options?: {
  nowFn?: () => number;
  backoffDelayFn?: (ms: number) => Promise<void>;
  retryDelayFn?: (ms: number, signal?: AbortSignal) => Promise<boolean>;
  preflightRetryMaxElapsedMs?: number;
  claim503MaxAttempts?: number;
  busyThreadMaxWaitMs?: number;
  statusFeedback?: StatusFeedbackConfig;
  env?: NodeJS.ProcessEnv;
}): TestHarness {
  const tempDir = mkdtempSync(join(tmpdir(), "dalton-gw-test-"));
  const baseConfig = loadConfig({
    GATEWAY_HOST: "127.0.0.1",
    GATEWAY_PORT: "0",
    INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
    DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    WEB_BASE_URL: "https://app.ginlix.ai",
    ...(options?.env ?? {}),
  });
  const config: GatewayConfig = options?.statusFeedback
    ? { ...baseConfig, statusFeedback: options.statusFeedback }
    : baseConfig;
  const backend = createMockBackend();
  const feishuAdapter = new ApprovalFakeChannelAdapter("feishu", 2000);
  const discordAdapter = new FakeChannelAdapter("discord", 2000);
  const weixinAdapter = new FakeChannelAdapter("weixin", 2000);
  const adapters = new Map<ChannelPlatform, FakeChannelAdapter>([
    ["feishu", feishuAdapter],
    ["discord", discordAdapter],
    ["weixin", weixinAdapter],
  ]);
  const app = createGatewayApp({
    config,
    backend,
    adapters,
    backoffDelayFn: options?.backoffDelayFn ?? (async () => undefined),
    retryDelayFn:
      options?.retryDelayFn ?? (async (_ms, signal) => !signal?.aborted),
    preflightRetryMaxElapsedMs: options?.preflightRetryMaxElapsedMs,
    claim503MaxAttempts: options?.claim503MaxAttempts,
    busyThreadMaxWaitMs: options?.busyThreadMaxWaitMs,
    nowFn: options?.nowFn,
  });

  return {
    tempDir,
    config,
    backend,
    feishuAdapter,
    discordAdapter,
    weixinAdapter,
    adapters,
    app,
    async cleanup(): Promise<void> {
      await app.stop();
      rmSync(tempDir, { recursive: true, force: true });
    },
  };
}

export async function fetchGatewayServer(
  app: GatewayApp,
  url: string,
  init?: RequestInit,
): Promise<{ status: number; json(): Promise<unknown> }> {
  try {
    return await fetch(url, init);
  } catch (err) {
    const cause = (err as { cause?: { code?: string } })?.cause;
    // EPERM: a sandbox that blocks loopback connect(). ECONNREFUSED: a test that addresses the
    // app by a portless URL without starting a listener. Both are served in process below.
    if (cause?.code !== "EPERM" && cause?.code !== "ECONNREFUSED") {
      throw err;
    }
    // Fallback when running inside a restricted sandbox that blocks loopback TCP `connect()`
    const parsed = new URL(url);
    const headers: Record<string, string> = {};
    if (init?.headers) {
      const h = new Headers(init.headers);
      h.forEach((v, k) => {
        headers[k.toLowerCase()] = v;
      });
    }
    const bodyText = typeof init?.body === "string" ? init.body : "";
    return await new Promise<{ status: number; json(): Promise<unknown> }>(
      (resolveRes) => {
        const reqIter = async function* () {
          if (bodyText.length > 0) {
            yield Buffer.from(bodyText, "utf8");
          }
        };
        const fakeReq = Object.assign(reqIter(), {
          method: init?.method ?? "GET",
          url: `${parsed.pathname}${parsed.search}`,
          headers,
        });
        let statusCode = 200;
        let responseBody = "";
        const fakeRes = {
          writeHead(code: number) {
            statusCode = code;
            return this;
          },
          end(chunk?: string | Buffer) {
            if (chunk !== undefined) {
              responseBody += Buffer.isBuffer(chunk)
                ? chunk.toString("utf8")
                : String(chunk);
            }
            resolveRes({
              status: statusCode,
              async json() {
                return responseBody ? JSON.parse(responseBody) : {};
              },
            });
          },
        };
        app.server.emit("request", fakeReq, fakeRes);
      },
    );
  }
}
