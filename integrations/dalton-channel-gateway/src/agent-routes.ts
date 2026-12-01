import {
  BackendHttpError,
  type BackendClient,
  type ChartSnapshotItem,
  type I4StateResponse,
} from "./backend-client.js";
import { canViewPlatformChat, type ChannelAdapter } from "./channels/adapter.js";
import {
  AUTOMATION_EMPTY_AFTER_TOOLS_SUMMARY,
  isChannelFallbackNoticeDeliveryKey,
} from "./shared/deliverable-text.js";
import {
  deliverTurnChartsAndWidgets,
  extractRunChartsAndWidgetsFromReplay,
  parseChartSnapshotsList,
  type CollectedChartLayerRef,
  type CollectedHtmlWidgetRef,
  type PendingChartDeliveryReceipt,
} from "./chart-snapshots.js";
import { DeliveryService } from "./delivery-service.js";
import type { DataTaskNotificationResponse } from "./data-task-notification-types.js";
import type {
  DataTaskNotificationService,
  ExecutionStateTracker,
} from "./data-task-notifications.js";
import {
  isLeaseSafetyMarginPauseError,
  isStaleGatewayEpochError,
} from "./gateway-lease.js";
import { createSequentialQueue, type SequentialQueue } from "./shared/keyed-queue.js";
import {
  type AgentAutomationOutputPutRequest,
  type AgentAutomationOutputPutResponse,
  type AgentAutomationRunFinishRequest,
  type AgentAutomationRunFinishTargetRow,
  type AgentAutomationRunStartRequest,
  type AgentAutomationTargetsResponse,
  type AgentCheckTargetRequest,
  type AgentCheckTargetResponse,
  type AgentSendRequest,
  type AgentSendResponse,
  type AgentSettingsAvailableResponse,
  type AgentSettingsPutResponse,
  type AgentSettingsResponse,
  type AgentTargetItem,
  type AgentTargetsResponse,
  type AgentTargetUnavailable,
  type AutomationRunTargetRecord,
  type AvailableChatItem,
  type ChannelPlatform,
  type DeliveryDefaultTarget,
  isSupportedPlatform,
  MAX_AUTOMATION_FINAL_TEXT_CHARS,
  SUPPORTED_PLATFORMS,
} from "./types.js";
import {
  notLinkedTargetMessage,
  personalChannelBindingsUrl,
} from "./commands.js";
import { DEFAULT_PENDING_FINALIZE_FLUSH_INTERVAL_MS } from "./config.js";

export const PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE =
  "本次结果含个人日历内容，已发送到你的私聊";

function isDmTargetAddress(address: string | null | undefined): boolean {
  const cleaned = (address ?? "").trim().toLowerCase();
  return cleaned.endsWith(":@me");
}

function platformFromAddress(address: string | null | undefined): ChannelPlatform | null {
  const prefix = (address ?? "").split(":", 1)[0]?.trim().toLowerCase() ?? "";
  if (prefix === "feishu" || prefix === "discord" || prefix === "weixin") {
    return prefix;
  }
  if (prefix === "wechat") {
    return "weixin";
  }
  return null;
}

export interface PendingAutomationFinalizeRecord {
  executionId: string;
  userId: string;
  status: AgentAutomationRunFinishRequest["status"];
  threadId: string | null;
  finalText: string | null;
  targets: AutomationRunTargetRecord[];
  attempts: number;
  notBefore?: number;
  failureNoticeEnabled?: boolean;
}

const MAX_PENDING_FINALIZE_RETRIES = 3;
const PENDING_FINALIZE_RETRY_DELAYS_MS = [1_500, 5_000, 15_000] as const;
const PERIODIC_DB_RECOVERY_FORCE_SEAL_MIN_AGE_MS = 60_000;

function isRecentTimestamp(
  iso: string | null | undefined,
  thresholdMs: number,
): boolean {
  if (typeof iso !== "string" || !iso.trim()) {
    return false;
  }
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) {
    return false;
  }
  return Date.now() - parsed < thresholdMs;
}

function isTransientFinishBackendError(err: unknown): boolean {
  if (isLeaseSafetyMarginPauseError(err) || isStaleGatewayEpochError(err)) {
    return false;
  }
  if (err instanceof BackendHttpError) {
    return (
      err.status === 0 ||
      err.status === 408 ||
      err.status === 429 ||
      err.status >= 500
    );
  }
  return true;
}

export class AgentRoutesHandler {
  private readonly backend: BackendClient;
  private readonly adapters: ReadonlyMap<ChannelPlatform, ChannelAdapter>;
  private readonly deliveryService: DeliveryService;
  private readonly dataTaskNotifications?: DataTaskNotificationService;
  private readonly failureNoticeQueue: SequentialQueue;
  private readonly webBaseUrl: string;
  private readonly pendingFinalizeFlushIntervalMs: number;
  private pendingFinalizeSweepTimer: ReturnType<typeof setInterval> | null = null;
  private pendingFinalizeSweepInFlight = false;
  private disposed = false;

  /**
   * Process-local set of `execution_id`s currently executing `/finish` (§1.2.7).
   * Distinguishes Shape A (claim & execute) from Shape B (concurrent caller sees mid-post rows).
   */
  readonly activeFinishExecutors = new Set<string>();
  private readonly finishExecutorOwners = new Map<string, symbol>();

  private tryAcquireFinishExecutor(executionId: string, owner: symbol): boolean {
    const key = this.canonicalAutomationExecutionId(executionId);
    if (this.activeFinishExecutors.has(key)) {
      return false;
    }
    this.activeFinishExecutors.add(key);
    this.finishExecutorOwners.set(key, owner);
    return true;
  }

  private releaseFinishExecutor(executionId: string, owner: symbol): void {
    const key = this.canonicalAutomationExecutionId(executionId);
    if (this.finishExecutorOwners.get(key) === owner) {
      this.finishExecutorOwners.delete(key);
      this.activeFinishExecutors.delete(key);
    }
  }

  /**
   * Process-local pending `:charts` I-7 receipts whose platform send succeeded
   * but whose I-7 progress write failed transiently, so subsequent `/finish`
   * retries can settle I-7 with the same `delivery_attempt` without resending.
   */
  private readonly pendingChartReceipts = new Map<
    string,
    PendingChartDeliveryReceipt
  >();

  /**
   * Process-local pending I-8 `mark_finished=true` writes that failed transiently
   * after target delivery, retained so background recovery or subsequent retries
   * can finish sealing the run instead of leaving it stuck in `finishing`.
   */
  readonly pendingFinalizations = new Map<string, PendingAutomationFinalizeRecord>();
  private readonly pendingFinalizeTimers = new Map<
    string,
    ReturnType<typeof setTimeout>
  >();

  constructor(options: {
    backend: BackendClient;
    adapters: ReadonlyMap<ChannelPlatform, ChannelAdapter>;
    deliveryService: DeliveryService;
    dataTaskNotifications?: DataTaskNotificationService;
    webBaseUrl: string;
    pendingFinalizeFlushIntervalMs?: number;
  }) {
    this.backend = options.backend;
    this.adapters = options.adapters;
    this.deliveryService = options.deliveryService;
    this.dataTaskNotifications = options.dataTaskNotifications;
    this.failureNoticeQueue = createSequentialQueue({ taskTimeoutMs: 180_000 });
    this.webBaseUrl = options.webBaseUrl.replace(/\/+$/, "");
    this.pendingFinalizeFlushIntervalMs =
      typeof options.pendingFinalizeFlushIntervalMs === "number" &&
      Number.isFinite(options.pendingFinalizeFlushIntervalMs) &&
      options.pendingFinalizeFlushIntervalMs >= 0
        ? options.pendingFinalizeFlushIntervalMs
        : DEFAULT_PENDING_FINALIZE_FLUSH_INTERVAL_MS;
  }

  isPendingFinalizationSweeperRunning(): boolean {
    return this.pendingFinalizeSweepTimer !== null;
  }

  startPendingFinalizationSweeper(intervalMs?: number): void {
    if (this.disposed || this.pendingFinalizeSweepTimer !== null) {
      return;
    }
    const effIntervalMs =
      typeof intervalMs === "number" &&
      Number.isFinite(intervalMs) &&
      intervalMs >= 0
        ? intervalMs
        : this.pendingFinalizeFlushIntervalMs;
    if (effIntervalMs <= 0) {
      return;
    }
    const timer = setInterval(() => {
      if (this.disposed || this.pendingFinalizeSweepInFlight) {
        return;
      }
      this.pendingFinalizeSweepInFlight = true;
      void this.flushPendingFinalizations({ fromPeriodicSweeper: true })
        .catch(() => {
          // Entries stay pending for subsequent sweep ticks.
        })
        .finally(() => {
          this.pendingFinalizeSweepInFlight = false;
        });
    }, effIntervalMs);
    timer.unref?.();
    this.pendingFinalizeSweepTimer = timer;
  }

  stopPendingFinalizationSweeper(): void {
    if (this.pendingFinalizeSweepTimer !== null) {
      clearInterval(this.pendingFinalizeSweepTimer);
      this.pendingFinalizeSweepTimer = null;
    }
  }

  dispose(): void {
    this.disposed = true;
    this.stopPendingFinalizationSweeper();
    for (const timer of this.pendingFinalizeTimers.values()) {
      clearTimeout(timer);
    }
    this.pendingFinalizeTimers.clear();
  }

  private clearPendingFinalization(executionId: string): void {
    const key = this.canonicalAutomationExecutionId(executionId);
    this.pendingFinalizations.delete(key);
    const timer = this.pendingFinalizeTimers.get(key);
    if (timer) {
      clearTimeout(timer);
      this.pendingFinalizeTimers.delete(key);
    }
  }

  private recordPendingFinalization(
    record: Omit<PendingAutomationFinalizeRecord, "attempts" | "notBefore">,
    scheduleAutoRetry = true,
  ): void {
    const key = this.canonicalAutomationExecutionId(record.executionId);
    const prev = this.pendingFinalizations.get(key);
    const nextAttempts = (prev?.attempts ?? 0) + 1;
    const willScheduleShortRetry =
      scheduleAutoRetry &&
      !this.disposed &&
      nextAttempts <= MAX_PENDING_FINALIZE_RETRIES;
    const delayIdx = Math.min(
      Math.max(0, nextAttempts - 1),
      PENDING_FINALIZE_RETRY_DELAYS_MS.length - 1,
    );
    const delayMs = PENDING_FINALIZE_RETRY_DELAYS_MS[delayIdx]!;
    const next: PendingAutomationFinalizeRecord = {
      ...record,
      attempts: nextAttempts,
      notBefore: willScheduleShortRetry ? Date.now() + delayMs : 0,
    };
    this.pendingFinalizations.set(key, next);
    if (!willScheduleShortRetry) {
      return;
    }
    const existingTimer = this.pendingFinalizeTimers.get(key);
    if (existingTimer) {
      clearTimeout(existingTimer);
    }
    const timer = setTimeout(() => {
      this.pendingFinalizeTimers.delete(key);
      if (this.disposed) return;
      void this.retryPendingFinalization(key).catch(() => {
        // Entry stays in pendingFinalizations for subsequent recovery attempts.
      });
    }, delayMs);
    timer.unref?.();
    this.pendingFinalizeTimers.set(key, timer);
  }

  /**
   * Recovery entry point for an unfinished I-8 `mark_finished=true` write.
   * Returns true if the run is now finalized (or no longer exists), false if still pending.
   */
  async retryPendingFinalization(
    executionId: string,
    options?: {
      scheduleAutoRetry?: boolean;
      callerHoldsExecutionLock?: boolean;
    },
  ): Promise<boolean> {
    const key = this.canonicalAutomationExecutionId(executionId);
    const rec = this.pendingFinalizations.get(key);
    if (!rec) {
      return true;
    }
    const acquiredHere = !options?.callerHoldsExecutionLock;
    const lockOwner = Symbol("retry-finalize");
    if (acquiredHere && !this.tryAcquireFinishExecutor(executionId, lockOwner)) {
      return false;
    }
    try {
      const finalized = await this.backend.finishAutomationRun(
        rec.executionId,
        {
          status: rec.status,
          thread_id: rec.threadId,
          final_text: rec.finalText,
          targets: rec.targets,
          mark_finished: true,
        },
        rec.userId,
      );
      if (
        finalized.status === 404 ||
        (finalized.status === 200 && finalized.data?.status === "finished")
      ) {
        this.clearPendingFinalization(executionId);
        return true;
      }
      return false;
    } catch (err) {
      if (isTransientFinishBackendError(err)) {
        this.recordPendingFinalization(
          {
            executionId: rec.executionId,
            userId: rec.userId,
            status: rec.status,
            threadId: rec.threadId,
            finalText: rec.finalText,
            targets: rec.targets,
            failureNoticeEnabled: rec.failureNoticeEnabled,
          },
          options?.scheduleAutoRetry ?? true,
        );
        return false;
      }
      throw err;
    } finally {
      if (acquiredHere) {
        this.releaseFinishExecutor(executionId, lockOwner);
      }
    }
  }

  async flushPendingFinalizations(options?: {
    fromPeriodicSweeper?: boolean;
    recoveryRetryDelayMs?: number;
  }): Promise<number> {
    if (this.disposed) {
      return 0;
    }
    const now = Date.now();
    let settled = 0;
    for (const executionId of [...this.pendingFinalizations.keys()]) {
      if (this.disposed) {
        break;
      }
      const rec = this.pendingFinalizations.get(executionId);
      if (!rec) {
        continue;
      }
      if (
        options?.fromPeriodicSweeper &&
        rec.attempts <= MAX_PENDING_FINALIZE_RETRIES &&
        typeof rec.notBefore === "number" &&
        rec.notBefore > now
      ) {
        continue;
      }
      if (
        this.activeFinishExecutors.has(
          this.canonicalAutomationExecutionId(executionId),
        )
      ) {
        continue;
      }
      try {
        if (await this.retryPendingFinalization(executionId)) {
          settled += 1;
        }
      } catch (err) {
        if (isStaleGatewayEpochError(err)) {
          return settled;
        }
        // Keep iterating remaining pending entries.
      }
    }

    if (
      !this.disposed &&
      typeof this.backend.listFinishingAutomationRuns === "function"
    ) {
      let dbFinishing: Awaited<
        ReturnType<NonNullable<BackendClient["listFinishingAutomationRuns"]>>
      >;
      try {
        dbFinishing = await this.backend.listFinishingAutomationRuns();
      } catch (err) {
        if (isStaleGatewayEpochError(err)) {
          return settled;
        }
        return settled;
      }
      if (dbFinishing.failure_notice_enabled === true) {
        for (const autoRun of dbFinishing.automation_runs ?? []) {
          if (this.disposed) {
            break;
          }
          if (autoRun.status !== "finishing") {
            continue;
          }
          const canonicalId = this.canonicalAutomationExecutionId(
            autoRun.execution_id,
          );
          if (
            this.activeFinishExecutors.has(canonicalId) ||
            this.pendingFinalizations.has(canonicalId)
          ) {
            continue;
          }
          try {
            const outcome = await this.executeAutomationRunFinishInternal({
              executionId: canonicalId,
              userId: autoRun.user_id,
              threadId: autoRun.thread_id,
              runId: autoRun.run_id ?? null,
              initialSnapshots: autoRun.chart_snapshots,
              outboundBlocked: autoRun.outbound_blocked,
              hasPersonalIntegrationData: autoRun.has_personal_integration_data,
              automationName: autoRun.automation_name,
              finishStatus: autoRun.finish_status ?? "completed",
              finalText: autoRun.final_text,
              strictDeliverableTextEnabled:
                autoRun.strict_deliverable_text_enabled ??
                dbFinishing.strict_deliverable_text_enabled,
              failureNoticeEnabled:
                autoRun.failure_notice_enabled ??
                dbFinishing.failure_notice_enabled,
              recoveryRetryDelayMs: options?.recoveryRetryDelayMs,
              fromPeriodicSweeper: options?.fromPeriodicSweeper === true,
              updatedAt: autoRun.updated_at ?? null,
              targets: autoRun.targets ?? [],
            });
            if (outcome.settled && !this.pendingFinalizations.has(canonicalId)) {
              settled += 1;
            }
          } catch (err) {
            if (isStaleGatewayEpochError(err)) {
              break;
            }
            // Keep iterating remaining finishing rows.
          }
        }
      }
    }
    return settled;
  }

  // -------------------------------------------------------------------------
  // §1.2.1 POST /agent/send
  // -------------------------------------------------------------------------
  async handleAgentSend(
    userId: string,
    body: AgentSendRequest,
  ): Promise<{ status: number; data: AgentSendResponse }> {
    const deliveryKey = DeliveryService.makeAgentSendDeliveryKey(body);
    const isModelFallbackNotice = isChannelFallbackNoticeDeliveryKey(deliveryKey);
    const isUcashDailyNotice = deliveryKey.startsWith("notice:ucash_daily:");
    const isStandaloneNotice = isModelFallbackNotice || isUcashDailyNotice;
    const trimmedTarget =
      typeof body.target === "string" ? body.target.trim() : "";
    const hasExplicitTarget = trimmedTarget.length > 0;
    const explicitTargetPrefix = hasExplicitTarget
      ? trimmedTarget.split(":", 1)[0]?.trim().toLowerCase() ?? ""
      : "";
    const effectivePlatform =
      explicitTargetPrefix === "feishu" ||
      explicitTargetPrefix === "discord" ||
      explicitTargetPrefix === "weixin"
        ? explicitTargetPrefix
        : (body.turn_platform ?? null);
    const isAutomationSend =
      typeof body.automation_execution_id === "string" &&
      body.automation_execution_id.trim().length > 0;
    const result = await this.deliveryService.executeDelivery({
      deliveryKey,
      // Daily unattended cash fallback reminders (`notice:ucash_daily:*`) use the
      // existing explicit-target proactive DM path (`kind: "agent_send"`, authorized
      // against the primary admin's bound DM target), not current-conversation `notice`.
      kind: isModelFallbackNotice ? "notice" : "agent_send",
      userId,
      threadId: isUcashDailyNotice ? null : body.thread_id,
      workspaceId: isUcashDailyNotice ? null : (body.workspace_id ?? null),
      runId: isUcashDailyNotice ? null : body.run_id,
      automationExecutionId: isUcashDailyNotice
        ? null
        : (body.automation_execution_id ?? null),
      platform: effectivePlatform,
      target: body.target ?? null,
      text: body.text ?? "",
      files: isStandaloneNotice ? [] : (body.files ?? []),
      replyToMessageId: null,
      newThread: isStandaloneNotice ? false : Boolean(body.new_thread),
      activityOrigin: isModelFallbackNotice
        ? "none"
        : isUcashDailyNotice || isAutomationSend || hasExplicitTarget
          ? "notification"
          : "conversation",
      retryDedupByTarget: isStandaloneNotice
        ? false
        : Boolean(body.retry_dedup_by_target),
      payloadDigest: isStandaloneNotice ? null : (body.payload_digest ?? null),
      sourceMessageId: isStandaloneNotice
        ? null
        : (body.source_message_id ?? null),
      capturedImages: isStandaloneNotice
        ? null
        : (body.captured_images ?? null),
      channelFallbackNotice:
        isStandaloneNotice || isAutomationSend
          ? null
          : (body.channel_fallback_notice ?? null),
      channelFallbackNoticeKey:
        isStandaloneNotice || isAutomationSend
          ? null
          : (body.channel_fallback_notice_key ?? null),
    });
    return { status: 200, data: result };
  }

  // -------------------------------------------------------------------------
  // §1.2.2 GET /agent/targets
  // -------------------------------------------------------------------------
  async handleGetTargets(
    userId: string,
    query: {
      thread_id?: string | null;
      run_id?: string | null;
      turn_platform?: string | null;
    },
  ): Promise<{ status: number; data: AgentTargetsResponse }> {
    const state = await this.backend.getChannelState({
      user_id: userId,
      thread_id: query.thread_id ?? null,
      run_id: query.run_id ?? null,
      platform: query.turn_platform ?? null,
    });

    const current = state.current_conversation?.address
      ? { address: state.current_conversation.address }
      : null;

    const targets: AgentTargetItem[] = [];
    const unavailable: AgentTargetUnavailable[] = [];
    const isExternalUser = state.user_tier === "external";
    const writableWsIds = await this.resolveWritableWorkspaceIds(userId, state);

    for (const platform of SUPPORTED_PLATFORMS) {
      const identity = state.identities?.[platform];
      if (!identity) {
        unavailable.push({
          platform,
          reason: "not_linked",
          message: notLinkedTargetMessage(this.webBaseUrl, platform),
        });
        continue;
      }

      const adapter = this.adapters.get(platform);
      if (!adapter || !adapter.isConfigured() || !adapter.isConnected()) {
        unavailable.push({
          platform,
          reason: "unavailable",
          message: `The ${platform} service is currently unavailable.`,
        });
        continue;
      }

      const appCfg = this.getAppConfig(state, platform);
      // When proactive `agent_messages.enabled === false`, omit non-current targets for this platform
      if (!appCfg.agent_messages.enabled) {
        continue;
      }

      const allowedSet = new Set(appCfg.agent_messages.allowed);
      const preferred = appCfg.preferred;
      const dmAddress = `${platform}:@me`;
      const dmName = identity.platform_username
        ? `${identity.platform_username} (DM)`
        : `${platform} DM`;

      if (allowedSet.has(dmAddress)) {
        targets.push({
          address: dmAddress,
          kind: "dm",
          name: dmName,
          preferred: preferred === dmAddress || preferred === null,
          thread: null,
        });
      }

      // External users and WeChat are never allowed group chat targets
      if (platform === "weixin" || isExternalUser) {
        continue;
      }

      const seenAddresses = new Set<string>([dmAddress]);
      const bindingByAddress = new Map<
        string,
        { name: string | null; workspace_id: string | null; last_used_at: number | null }
      >();
      for (const b of state.chat_bindings ?? []) {
        if (b.platform === platform && b.chat_address) {
          bindingByAddress.set(b.chat_address, {
            name: b.chat_name,
            workspace_id: b.workspace_id,
            last_used_at: b.last_used_at,
          });
        }
      }

      // Only list group chats that are in `agent_messages.allowed`
      // AND registered in BOTH the user's personal `chats` AND global `chat_bindings`
      // (`src/dalton/database/channel_gateway.py:348-349, 2879-2897`), with write access to any bound workspace
      const candidateAddresses = new Set<string>();
      for (const addr of allowedSet) {
        if (addr !== dmAddress) {
          candidateAddresses.add(addr);
        }
      }

      for (const addr of candidateAddresses) {
        if (seenAddresses.has(addr)) continue;
        const inUserChats = Object.prototype.hasOwnProperty.call(appCfg.chats, addr);
        const meta = bindingByAddress.get(addr);
        if (!inUserChats || !meta) {
          continue;
        }
        const boundWs = meta.workspace_id ?? appCfg.chats[addr]?.workspace_id ?? null;
        if (boundWs && !writableWsIds.has(boundWs)) {
          continue;
        }
        seenAddresses.add(addr);
        targets.push({
          address: addr,
          kind: platform === "discord" ? "channel" : "group",
          name: meta.name || appCfg.chats[addr]?.name || addr,
          preferred: preferred === addr,
          thread:
            typeof meta.last_used_at === "number"
              ? { last_used_at: meta.last_used_at }
              : null,
        });
      }
    }

    return {
      status: 200,
      data: {
        current,
        targets,
        unavailable,
        settings_url: personalChannelBindingsUrl(this.webBaseUrl),
      },
    };
  }

  // -------------------------------------------------------------------------
  // §1.2.3 GET /agent/settings & PUT /agent/settings
  // -------------------------------------------------------------------------
  async handleGetSettings(
    userId: string,
  ): Promise<{ status: number; data: AgentSettingsResponse }> {
    const state = await this.backend.getChannelState({ user_id: userId });
    const apps = structuredClone(state.settings?.apps ?? {});
    const nameByAddr = new Map<string, string>();
    for (const b of state.chat_bindings ?? []) {
      if (b.chat_address && b.chat_name) {
        nameByAddr.set(b.chat_address, b.chat_name);
      }
    }

    for (const [key, val] of Object.entries(apps)) {
      if (key === "default" || !val || typeof val !== "object") continue;
      const appObj = val as Record<string, unknown>;
      if (appObj.chats && typeof appObj.chats === "object") {
        const chatsObj = appObj.chats as Record<string, Record<string, unknown>>;
        for (const [addr, binding] of Object.entries(chatsObj)) {
          if (binding && typeof binding === "object") {
            binding.name = nameByAddr.get(addr) ?? binding.name ?? null;
          }
        }
      }
    }

    return {
      status: 200,
      data: {
        version: state.settings?.version ?? "0",
        settings: apps,
      },
    };
  }

  async handlePutSettings(
    userId: string,
    body: { version: string; settings: Record<string, unknown> },
  ): Promise<{ status: number; data: AgentSettingsPutResponse }> {
    const res = await this.backend.putChannelSettings({
      user_id: userId,
      version: body.version,
      settings: body.settings,
    });

    if (res.status === 200) {
      return {
        status: 200,
        data: {
          version: res.data.version ?? body.version,
          changes: res.data.changes ?? [],
        },
      };
    }

    if (res.status === 409) {
      return {
        status: 409,
        data: {
          code: "version_conflict",
          message:
            res.data.message ??
            "Channel settings were modified elsewhere; read channels.json again and retry.",
        },
      };
    }

    if (res.status === 403) {
      const msg =
        res.data.detail ??
        res.data.message ??
        "You do not have permission to modify one or more group chat bindings.";
      return {
        status: 400,
        data: {
          code: "invalid",
          message: msg,
          problems: [{ field: "chats", message: msg }],
        },
      };
    }

    if (res.status === 400) {
      return {
        status: 400,
        data: {
          code: res.data.code ?? "invalid",
          message: res.data.message ?? "Invalid channel settings.",
          problems: res.data.problems ?? [],
        },
      };
    }

    return {
      status: res.status,
      data: {
        message: res.data.message ?? res.data.detail ?? "Failed to save channel settings.",
        ...(res.data.applied ? { applied: res.data.applied } : {}),
      },
    };
  }

  // -------------------------------------------------------------------------
  // §1.2.4 GET /agent/settings/available
  // -------------------------------------------------------------------------
  async handleGetSettingsAvailable(
    userId: string,
  ): Promise<{ status: number; data: AgentSettingsAvailableResponse }> {
    const state = await this.backend.getChannelState({ user_id: userId });
    const apps: AgentSettingsAvailableResponse["apps"] = {};

    for (const platform of SUPPORTED_PLATFORMS) {
      const identity = state.identities?.[platform];
      if (!identity) continue;

      const listing = await this.collectAvailableChatsForPlatform(
        userId,
        platform,
        identity.platform_user_id,
        identity.platform_username,
        state,
      );
      apps[platform] = listing;
    }

    return { status: 200, data: { apps } };
  }

  // -------------------------------------------------------------------------
  // §1.2.5 POST /agent/check-target
  // -------------------------------------------------------------------------
  async handleCheckTarget(
    userId: string,
    body: AgentCheckTargetRequest,
  ): Promise<{ status: number; data: AgentCheckTargetResponse }> {
    const rawAddress = (body.address ?? "").trim();
    if (!rawAddress) {
      return {
        status: 200,
        data: {
          ok: false,
          address: null,
          message: "Target address cannot be empty.",
        },
      };
    }

    const [rawPlat, ...restParts] = rawAddress.split(":");
    const platform = (rawPlat ?? "").toLowerCase();
    let rest = restParts.join(":").trim();

    if (!isSupportedPlatform(platform)) {
      return {
        status: 200,
        data: {
          ok: false,
          address: null,
          message: `Unsupported platform "${platform}". Supported platforms: feishu, discord, weixin.`,
        },
      };
    }

    const state = await this.backend.getChannelState({
      user_id: userId,
      platform,
    });
    const identity = state.identities?.[platform];
    if (!identity) {
      return {
        status: 200,
        data: {
          ok: false,
          address: null,
          message: `You have not linked your ${platform} account yet.`,
        },
      };
    }

    const appCfg = this.getAppConfig(state, platform);
    if (
      !rest &&
      appCfg.preferred &&
      appCfg.preferred !== `${platform}:@me` &&
      appCfg.preferred.startsWith(`${platform}:`)
    ) {
      rest = appCfg.preferred.slice(platform.length + 1).trim();
    }

    // Bare platform name (with default DM preferred) or `<platform>:@me` resolves to `<platform>:@me`
    if (!rest || rest.toLowerCase() === "@me") {
      return {
        status: 200,
        data: {
          ok: true,
          address: `${platform}:@me`,
          message: null,
        },
      };
    }

    if (platform === "weixin") {
      return {
        status: 200,
        data: {
          ok: false,
          address: null,
          message: "WeChat supports direct messages only (weixin:@me).",
        },
      };
    }

    if (state.user_tier === "external") {
      return {
        status: 200,
        data: {
          ok: false,
          address: null,
          message: "External users cannot deliver to group chats.",
        },
      };
    }

    const canonicalAddress = `${platform}:${rest}`;
    const writableWsIds = await this.resolveWritableWorkspaceIds(userId, state);
    const binding = (state.chat_bindings ?? []).find(
      (b) => b.platform === platform && b.chat_address === canonicalAddress,
    );
    const inUserChats = Object.prototype.hasOwnProperty.call(
      appCfg.chats,
      canonicalAddress,
    );

    // Group target must be registered in BOTH user's personal `chats` AND global `chat_bindings`
    // (`src/dalton/database/channel_gateway.py:348-349, 2897` `_verify_group_target_deliverable`)
    if (!binding || !inUserChats) {
      return {
        status: 200,
        data: {
          ok: false,
          address: null,
          message: `Group chat ${canonicalAddress} is not registered in your channel settings or you do not have permission to use it.`,
        },
      };
    }

    // Check workspace write permission if the group is bound to a workspace
    const boundWs =
      binding.workspace_id ?? appCfg.chats[canonicalAddress]?.workspace_id ?? null;
    if (boundWs && !writableWsIds.has(boundWs)) {
      return {
        status: 200,
        data: {
          ok: false,
          address: null,
          message: "You do not have write access to the group's bound workspace.",
        },
      };
    }

    const adapter = this.adapters.get(platform);
    if (adapter?.checkTargetLive) {
      const liveCheck = await adapter.checkTargetLive({
        userId,
        platformUserId: identity.platform_user_id,
        address: canonicalAddress,
        purpose: body.purpose ?? "automation",
      });
      if (!liveCheck.ok) {
        return {
          status: 200,
          data: {
            ok: false,
            address: null,
            message: liveCheck.message ?? `Target ${canonicalAddress} is not reachable.`,
          },
        };
      }
      return {
        status: 200,
        data: {
          ok: true,
          address: liveCheck.address ?? canonicalAddress,
          name: binding.chat_name ?? appCfg.chats[canonicalAddress]?.name ?? null,
          message: null,
        },
      };
    }

    return {
      status: 200,
      data: {
        ok: true,
        address: canonicalAddress,
        name: binding.chat_name ?? appCfg.chats[canonicalAddress]?.name ?? null,
        message: null,
      },
    };
  }

  // -------------------------------------------------------------------------
  // §1.2.6 GET /agent/automation-targets & PUT /agent/automation-output
  // -------------------------------------------------------------------------
  async handleGetAutomationTargets(
    userId: string,
    workspaceId?: string | null,
  ): Promise<{ status: number; data: AgentAutomationTargetsResponse }> {
    const state = await this.backend.getChannelState({ user_id: userId });
    const apps: AgentAutomationTargetsResponse["apps"] = {};

    for (const platform of SUPPORTED_PLATFORMS) {
      const identity = state.identities?.[platform];
      if (!identity) continue;

      const listing = await this.collectAvailableChatsForPlatform(
        userId,
        platform,
        identity.platform_user_id,
        identity.platform_username,
        state,
      );
      const nameByAddr = new Map<string, string>();
      for (const c of listing.chats) {
        nameByAddr.set(c.address, c.name);
      }

      const appCfg = this.getAppConfig(state, platform);
      const defaultAddress =
        workspaceId && appCfg.automation_output[workspaceId]
          ? appCfg.automation_output[workspaceId]!
          : null;

      const dmAddress = `${platform}:@me`;
      const dmName = nameByAddr.get(dmAddress) ?? "Direct Messages";

      let defaultTarget: DeliveryDefaultTarget;

      if (defaultAddress) {
        defaultTarget = {
          address: defaultAddress,
          name: nameByAddr.get(defaultAddress) ?? defaultAddress,
          via: "workspace",
        };
      } else if (appCfg.preferred && appCfg.preferred !== dmAddress) {
        defaultTarget = {
          address: appCfg.preferred,
          name: nameByAddr.get(appCfg.preferred) ?? appCfg.preferred,
          via: "preferred",
        };
      } else {
        defaultTarget = {
          address: dmAddress,
          name: dmName,
          via: "dm",
        };
      }

      apps[platform] = {
        chats: listing.chats,
        default: defaultTarget,
        default_address: defaultAddress,
        resolves_to: defaultTarget,
        error: listing.error,
      };
    }

    return { status: 200, data: { apps } };
  }

  async handlePutAutomationOutput(
    userId: string,
    body: AgentAutomationOutputPutRequest,
  ): Promise<{ status: number; data: AgentAutomationOutputPutResponse }> {
    const platform = (body.platform ?? "").trim().toLowerCase();
    if (!isSupportedPlatform(platform)) {
      const msg = `Unsupported platform "${body.platform}".`;
      return {
        status: 400,
        data: {
          message: msg,
          problems: [{ field: "platform", message: msg }],
        },
      };
    }

    let normalizedAddress: string | null = null;
    if (body.address !== null && body.address !== undefined && body.address !== "") {
      const checkRes = await this.handleCheckTarget(userId, {
        address: body.address,
        purpose: "automation",
      });
      if (!checkRes.data.ok || !checkRes.data.address) {
        const msg = checkRes.data.message ?? "Invalid automation output address.";
        return {
          status: 400,
          data: {
            message: msg,
            problems: [{ field: "address", message: msg }],
          },
        };
      }
      normalizedAddress = checkRes.data.address;
    }

    const putRes = await this.backend.putChannelSettings({
      user_id: userId,
      automation_output_update: {
        workspace_id: body.workspace_id,
        platform,
        address: normalizedAddress,
      },
    });

    if (putRes.status === 200) {
      let friendlyName: string | null = null;
      if (normalizedAddress) {
        const state = await this.backend.getChannelState({
          user_id: userId,
          platform,
        });
        if (normalizedAddress === `${platform}:@me`) {
          const uname = state.identities?.[platform]?.platform_username;
          friendlyName = uname ? `Direct Messages (${uname})` : "Direct Messages";
        } else {
          const found = (state.chat_bindings ?? []).find(
            (b) => b.platform === platform && b.chat_address === normalizedAddress,
          );
          friendlyName = found?.chat_name ?? putRes.data.name ?? normalizedAddress;
        }
      }
      return {
        status: 200,
        data: {
          address: normalizedAddress,
          name: friendlyName,
        },
      };
    }

    if (putRes.status === 409) {
      return {
        status: 409,
        data: {
          message:
            putRes.data.message ??
            "The default is being changed elsewhere. Try again.",
        },
      };
    }

    return {
      status: 400,
      data: {
        message: putRes.data.message ?? putRes.data.detail ?? "The default was not saved.",
        problems: putRes.data.problems ?? [],
      },
    };
  }

  // -------------------------------------------------------------------------
  // §1.2.7 POST /agent/automation-runs & POST /agent/automation-runs/{id}/finish
  // -------------------------------------------------------------------------
  async handleStartAutomationRun(
    userId: string,
    body: AgentAutomationRunStartRequest,
  ): Promise<{ status: number; data: { targets: AutomationRunTargetRecord[] } }> {
    const res = await this.backend.startAutomationRun({
      execution_id: body.execution_id,
      user_id: userId,
      workspace_id: body.workspace_id ?? null,
      thread_id: body.thread_id ?? null,
      automation_name: body.automation_name ?? "",
      entries: body.entries ?? [],
    });
    return { status: 200, data: { targets: res.targets } };
  }

  private canonicalAutomationExecutionId(rawExecutionId: string): string {
    const trimmed = String(rawExecutionId || "").trim();
    const dot = trimmed.lastIndexOf(".");
    if (dot > 0) {
      const base = trimmed.slice(0, dot);
      const suffix = trimmed.slice(dot + 1);
      if (/^\d+$/.test(suffix) && Number(suffix) >= 2 && /^[0-9a-fA-F-]{36}$/.test(base)) {
        return base.toLowerCase();
      }
    }
    return trimmed.toLowerCase();
  }

  async handleFinishAutomationRun(
    userId: string,
    executionId: string,
    body: AgentAutomationRunFinishRequest,
  ): Promise<{
    status: number;
    data: {
      targets?: AgentAutomationRunFinishTargetRow[];
      detail?: string;
      retryable?: boolean;
    };
  }> {
    const lockExecutionId = this.canonicalAutomationExecutionId(executionId);
    // Shape B check: if another caller in this gateway process is already finishing `executionId`,
    // never enter execution or write `finished`; return a retryable response while in flight
    // (or Shape C if the first caller already transitioned the row to `finished`).
    if (
      this.activeFinishExecutors.has(lockExecutionId) ||
      this.activeFinishExecutors.has(executionId)
    ) {
      let current: Awaited<ReturnType<BackendClient["finishAutomationRun"]>>;
      try {
        current = await this.backend.finishAutomationRun(
          executionId,
          {
            status: body.status,
            thread_id: body.thread_id ?? null,
            run_id: body.run_id ?? null,
            final_text: body.final_text ?? null,
            mark_finished: false,
          },
          userId,
        );
      } catch (err) {
        if (isTransientFinishBackendError(err)) {
          return {
            status: 503,
            data: {
              detail:
                "Backend temporarily unavailable while checking automation run finish; retry finish to settle.",
              retryable: true,
            },
          };
        }
        throw err;
      }
      if (current.status === 404 || !current.data) {
        return { status: 404, data: { detail: "Unknown execution_id" } };
      }
      if (
        current.data.status === "finished" &&
        current.data.previous_status === "finished"
      ) {
        const finishedRows: AgentAutomationRunFinishTargetRow[] = (
          current.data.targets ?? []
        ).map((t) => ({
          entry: t.entry,
          address: t.address ?? null,
          name: t.name ?? null,
          reached: Boolean(t.reached),
          via: t.via ?? null,
          error: t.error ?? (t.ok === false ? (t.message ?? "Failed") : null),
        }));
        return { status: 200, data: { targets: finishedRows } };
      }
      const inFlightRows: AgentAutomationRunFinishTargetRow[] = (
        current.data.targets ?? []
      ).map((t) => {
        if (!t.ok) {
          return {
            entry: t.entry,
            address: t.address,
            name: t.name,
            reached: false,
            via: null,
            error: t.message ?? "Target was not resolved at start.",
          };
        }
        if (t.reached || t.via) {
          return {
            entry: t.entry,
            address: t.address,
            name: t.name,
            reached: Boolean(t.reached),
            via: t.via ?? null,
            error: t.error ?? null,
          };
        }
        // Still being posted (`reached: false, via: null, error: null` -> `_still_posting` is true)
        return {
          entry: t.entry,
          address: t.address,
          name: t.name,
          reached: false,
          via: null,
          error: null,
        };
      });
      return {
        status: 503,
        data: {
          detail:
            "Another finish request is already delivering this automation run; retry finish to settle.",
          retryable: true,
          targets: inFlightRows,
        },
      };
    }

    // BW2: Acquire in-process execution ownership synchronously BEFORE the first `await`
    // (I-8 `finishAutomationRun`) so two concurrent `/finish` calls cannot both pass the
    // active check before I-8 returns.
    const lockOwner = Symbol("http-finish");
    if (!this.tryAcquireFinishExecutor(lockExecutionId, lockOwner)) {
      return {
        status: 503,
        data: {
          detail:
            "Another finish request is already delivering this automation run; retry finish to settle.",
          retryable: true,
        },
      };
    }
    const heldLockIds = new Set<string>([lockExecutionId]);
    try {
      let claimed: Awaited<ReturnType<BackendClient["finishAutomationRun"]>>;
      try {
        claimed = await this.backend.finishAutomationRun(
          executionId,
          {
            status: body.status,
            thread_id: body.thread_id ?? null,
            run_id: body.run_id ?? null,
            final_text: body.final_text ?? null,
            mark_finished: false,
          },
          userId,
        );
      } catch (err) {
        if (isTransientFinishBackendError(err)) {
          return {
            status: 503,
            data: {
              detail:
                "Backend temporarily unavailable while claiming automation run finish; retry finish to settle.",
              retryable: true,
            },
          };
        }
        throw err;
      }

      if (claimed.status === 404 || !claimed.data) {
        this.clearPendingFinalization(executionId);
        return { status: 404, data: { detail: "Unknown execution_id" } };
      }

      // Shape C: already `finished` in DB
      if (
        claimed.data.status === "finished" &&
        claimed.data.previous_status === "finished"
      ) {
        this.clearPendingFinalization(executionId);
        const finishedRows: AgentAutomationRunFinishTargetRow[] = (
          claimed.data.targets ?? []
        ).map((t) => ({
          entry: t.entry,
          address: t.address ?? null,
          name: t.name ?? null,
          reached: Boolean(t.reached),
          via: t.via ?? null,
          error: t.error ?? (t.ok === false ? (t.message ?? "Failed") : null),
        }));
        return { status: 200, data: { targets: finishedRows } };
      }

      // Unify delivery dedup key with startup recovery by always using the canonical
      // execution_id returned by the backend (never a `<uuid>.2` retry alias).
      const resolvedExecutionId =
        claimed.data.execution_id?.trim() || lockExecutionId;
      if (!heldLockIds.has(resolvedExecutionId)) {
        if (!this.tryAcquireFinishExecutor(resolvedExecutionId, lockOwner)) {
          return {
            status: 503,
            data: {
              detail:
                "Another finish request is already delivering this automation run; retry finish to settle.",
              retryable: true,
              targets: (claimed.data.targets ?? []).map((t) => ({
                entry: t.entry,
                address: t.address ?? null,
                name: t.name ?? null,
                reached: Boolean(t.reached),
                via: t.via ?? null,
                error: t.ok === false ? (t.message ?? "Target was not resolved at start.") : (t.error ?? null),
              })),
            },
          };
        }
        heldLockIds.add(resolvedExecutionId);
      }

      // Shape A: execute finish deliveries and finalize in DB
      const detailed = await this.executeAutomationRunFinishDetailed(
        {
          executionId: resolvedExecutionId,
          userId: claimed.data.user_id || userId,
          threadId: claimed.data.thread_id ?? body.thread_id ?? null,
          runId: claimed.data.run_id ?? null,
          initialSnapshots: claimed.data.chart_snapshots,
          outboundBlocked: claimed.data.outbound_blocked,
          hasPersonalIntegrationData: Boolean(
            claimed.data.has_personal_integration_data ||
              body.has_personal_integration_data,
          ),
          automationName: claimed.data.automation_name,
          finishStatus:
            (body.status ??
              claimed.data.finish_status ??
              "completed") as AgentAutomationRunFinishRequest["status"],
          finalText: body.final_text ?? claimed.data.final_text ?? null,
          strictDeliverableTextEnabled: claimed.data.strict_deliverable_text_enabled,
          failureNoticeEnabled: claimed.data.failure_notice_enabled === true,
          forceSealNoticeFailure: body.final_attempt === true,
          isRecovery: false,
          targets: claimed.data.targets ?? [],
        },
        { callerHoldsExecutionLock: true },
      );

      if (
        detailed.replayPending ||
        detailed.chartsInFlight ||
        detailed.noticeRetryable ||
        detailed.finalizeRetryable
      ) {
        return {
          status: 503,
          data: {
            detail: detailed.finalizeRetryable
              ? "Finalizing automation run state encountered a transient error; retry finish to settle."
              : detailed.noticeRetryable
                ? "Automation status notice delivery encountered a transient error; retry finish to settle."
                : detailed.chartsInFlight
                  ? "Automation charts or widgets are still being delivered; retry finish to settle."
                  : "Target run replay could not be completed yet; retry finish to settle charts and widgets.",
            retryable: true,
            targets: detailed.targets,
          },
        };
      }

      return { status: 200, data: { targets: detailed.targets } };
    } finally {
      for (const id of heldLockIds) {
        this.releaseFinishExecutor(id, lockOwner);
      }
    }
  }

  /**
   * Shared executor for Shape A of `POST /agent/automation-runs/{execution_id}/finish`
   * and startup/periodic recovery of `dalton_channel_automation_runs` in `status == 'finishing'` (§5.2 Step 2.4).
   */
  async executeAutomationRunFinish(params: {
    executionId: string;
    userId: string;
    threadId: string | null;
    runId?: string | null;
    initialSnapshots?: ChartSnapshotItem[];
    outboundBlocked?: boolean;
    hasPersonalIntegrationData?: boolean;
    automationName: string;
    finishStatus: AgentAutomationRunFinishRequest["status"];
    finalText: string | null;
    strictDeliverableTextEnabled?: boolean;
    failureNoticeEnabled?: boolean;
    recoveryRetryDelayMs?: number;
    fromPeriodicSweeper?: boolean;
    updatedAt?: string | null;
    targets: AutomationRunTargetRecord[];
  }): Promise<AgentAutomationRunFinishTargetRow[]> {
    const res = await this.executeAutomationRunFinishInternal(params);
    return res.targets;
  }

  private async executeAutomationRunFinishInternal(params: {
    executionId: string;
    userId: string;
    threadId: string | null;
    runId?: string | null;
    initialSnapshots?: ChartSnapshotItem[];
    outboundBlocked?: boolean;
    hasPersonalIntegrationData?: boolean;
    automationName: string;
    finishStatus: AgentAutomationRunFinishRequest["status"];
    finalText: string | null;
    strictDeliverableTextEnabled?: boolean;
    failureNoticeEnabled?: boolean;
    recoveryRetryDelayMs?: number;
    fromPeriodicSweeper?: boolean;
    updatedAt?: string | null;
    targets: AutomationRunTargetRecord[];
  }): Promise<{
    targets: AgentAutomationRunFinishTargetRow[];
    settled: boolean;
  }> {
    const canonicalId = this.canonicalAutomationExecutionId(params.executionId);
    const lockOwner = Symbol(
      params.fromPeriodicSweeper ? "periodic-recovery-finish" : "startup-recovery-finish",
    );
    if (!this.tryAcquireFinishExecutor(canonicalId, lockOwner)) {
      return {
        targets: params.targets.map((t) => ({
          entry: t.entry,
          address: t.address ?? null,
          name: t.name ?? null,
          reached: Boolean(t.reached),
          via: t.via ?? null,
          error:
            t.error ??
            (t.ok === false ? (t.message ?? "Target could not be resolved.") : null),
        })),
        settled: false,
      };
    }

    try {
      let detailed = await this.executeAutomationRunFinishDetailed(
        {
          ...params,
          executionId: canonicalId,
          failureNoticeEnabled: params.failureNoticeEnabled === true,
          isRecovery: true,
          forceSealNoticeFailure: false,
        },
        { callerHoldsExecutionLock: true },
      );

      if (detailed.noticeRetryable && !detailed.replayPending && !detailed.chartsInFlight) {
        // Periodic DB recovery must not force-seal a freshly entered `finishing` run while
        // the backend is still in its normal retry window; only force-seal once stale.
        const allowForceSeal =
          !params.fromPeriodicSweeper ||
          !isRecentTimestamp(params.updatedAt, PERIODIC_DB_RECOVERY_FORCE_SEAL_MIN_AGE_MS);
        if (!allowForceSeal) {
          return { targets: detailed.targets, settled: false };
        }

        const delayMs =
          typeof params.recoveryRetryDelayMs === "number" && params.recoveryRetryDelayMs >= 0
            ? params.recoveryRetryDelayMs
            : 500;
        if (delayMs > 0) {
          await new Promise((resolve) => setTimeout(resolve, delayMs));
        }
        if (this.disposed) {
          return { targets: detailed.targets, settled: false };
        }

        let refreshedTargets = params.targets;
        if (typeof this.backend.listFinishingAutomationRuns === "function") {
          let dbRecheck: Awaited<
            ReturnType<NonNullable<BackendClient["listFinishingAutomationRuns"]>>
          >;
          try {
            dbRecheck = await this.backend.listFinishingAutomationRuns();
          } catch (err) {
            if (isStaleGatewayEpochError(err)) {
              throw err;
            }
            // Transient DB recheck failure: leave unsealed for the next recovery pass.
            return { targets: detailed.targets, settled: false };
          }
          if (params.fromPeriodicSweeper && dbRecheck.failure_notice_enabled !== true) {
            return { targets: detailed.targets, settled: false };
          }
          const matchingRow = (dbRecheck.automation_runs ?? []).find(
            (row) =>
              this.canonicalAutomationExecutionId(row.execution_id) === canonicalId &&
              row.status === "finishing",
          );
          if (!matchingRow) {
            // Already finished or removed in DB; do not re-deliver or force-seal.
            this.clearPendingFinalization(canonicalId);
            return { targets: detailed.targets, settled: true };
          }
          if (Array.isArray(matchingRow.targets)) {
            refreshedTargets = matchingRow.targets;
          }
        }

        detailed = await this.executeAutomationRunFinishDetailed(
          {
            ...params,
            executionId: canonicalId,
            targets: refreshedTargets,
            failureNoticeEnabled: params.failureNoticeEnabled === true,
            isRecovery: true,
            forceSealNoticeFailure: true,
          },
          { callerHoldsExecutionLock: true },
        );
      }

      if (detailed.finalizeRetryable) {
        const delayMs =
          typeof params.recoveryRetryDelayMs === "number" && params.recoveryRetryDelayMs >= 0
            ? params.recoveryRetryDelayMs
            : 500;
        if (delayMs > 0) {
          await new Promise((resolve) => setTimeout(resolve, delayMs));
        }
        if (!this.disposed) {
          const retried = await this.retryPendingFinalization(canonicalId, {
            scheduleAutoRetry: !params.fromPeriodicSweeper,
            callerHoldsExecutionLock: true,
          });
          return { targets: detailed.targets, settled: retried };
        }
        return { targets: detailed.targets, settled: false };
      }

      const settled =
        !detailed.replayPending &&
        !detailed.chartsInFlight &&
        !detailed.noticeRetryable &&
        !detailed.finalizeRetryable;
      return { targets: detailed.targets, settled };
    } finally {
      this.releaseFinishExecutor(canonicalId, lockOwner);
    }
  }

  private async executeAutomationRunFinishDetailed(
    params: {
      executionId: string;
      userId: string;
      threadId: string | null;
      runId?: string | null;
      initialSnapshots?: ChartSnapshotItem[];
      outboundBlocked?: boolean;
      hasPersonalIntegrationData?: boolean;
      automationName: string;
      finishStatus: AgentAutomationRunFinishRequest["status"];
      finalText: string | null;
      strictDeliverableTextEnabled?: boolean;
      failureNoticeEnabled?: boolean;
      forceSealNoticeFailure?: boolean;
      isRecovery?: boolean;
      targets: AutomationRunTargetRecord[];
    },
    opts?: { callerHoldsExecutionLock?: boolean },
  ): Promise<{
    targets: AgentAutomationRunFinishTargetRow[];
    replayPending: boolean;
    chartsInFlight: boolean;
    noticeRetryable: boolean;
    finalizeRetryable: boolean;
    replayRetryable: boolean;
    replayHttpStatus: number | null;
  }> {
    const {
      executionId,
      userId,
      threadId,
      automationName,
      finishStatus,
      finalText,
      targets,
    } = params;

    const acquiredHere = !opts?.callerHoldsExecutionLock;
    const lockOwner = Symbol("detail-finish");
    if (acquiredHere && !this.tryAcquireFinishExecutor(executionId, lockOwner)) {
      return {
        targets: targets.map((t) => ({
          entry: t.entry,
          address: t.address ?? null,
          name: t.name ?? null,
          reached: Boolean(t.reached),
          via: t.via ?? null,
          error:
            t.error ??
            (t.ok === false ? (t.message ?? "Target could not be resolved.") : null),
        })),
        replayPending: false,
        chartsInFlight: false,
        noticeRetryable: true,
        finalizeRetryable: false,
        replayRetryable: false,
        replayHttpStatus: null,
      };
    }
    try {
      const results: AutomationRunTargetRecord[] = [];
      let truncatedFinalText = (finalText ?? "").trim();
      if (truncatedFinalText.length > MAX_AUTOMATION_FINAL_TEXT_CHARS) {
        truncatedFinalText =
          truncatedFinalText.slice(0, MAX_AUTOMATION_FINAL_TEXT_CHARS - 1).trimEnd() +
          "…";
      }

      // Recover chart layers, snapshots, and widgets for completed automation runs
      // so DM snapshots and deep links are delivered alongside automation text.
      const effectiveRunId = params.runId?.trim() || null;
      let autoInitialSnapshots = parseChartSnapshotsList(params.initialSnapshots);
      let autoCharts: CollectedChartLayerRef[] = [];
      let autoWidgets: CollectedHtmlWidgetRef[] = [];
      let autoOutboundBlocked: boolean | undefined =
        typeof params.outboundBlocked === "boolean" ? params.outboundBlocked : undefined;

      let replayTargetMissing = false;
      let replayDenied = false;
      let replayRetryable = false;
      let replayHttpStatus: number | null = null;
      if (
        finishStatus === "completed" &&
        threadId &&
        effectiveRunId &&
        (typeof this.backend.replayThreadRun === "function" ||
          typeof this.backend.replayThreadMessages === "function")
      ) {
        try {
          const recovered = await extractRunChartsAndWidgetsFromReplay({
            backend: this.backend,
            userId,
            threadId,
            targetRunId: effectiveRunId,
            executionId,
          });
          replayHttpStatus = recovered.httpStatus ?? null;
          if (!recovered.found) {
            if (replayHttpStatus === 403 && !recovered.retryable) {
              // Permanent permission/platform-capability refusal: settle targets
              // according to their permissions instead of looping 503 in `finishing`.
              replayDenied = true;
            } else {
              replayTargetMissing = true;
              replayRetryable = Boolean(recovered.retryable);
            }
          } else {
            autoCharts = recovered.charts;
            autoWidgets = recovered.widgets;
            if (recovered.snapshots.length > 0) {
              if (autoInitialSnapshots.length === 0) {
                autoInitialSnapshots = recovered.snapshots;
              } else {
                const merged = new Map<string, ChartSnapshotItem>();
                for (const s of autoInitialSnapshots) {
                  merged.set(`${s.chart_id}\0${s.layer_id}`, s);
                }
                for (const s of recovered.snapshots) {
                  merged.set(`${s.chart_id}\0${s.layer_id}`, s);
                }
                autoInitialSnapshots = [...merged.values()];
              }
            }
            if (typeof recovered.outboundBlocked === "boolean") {
              autoOutboundBlocked =
                autoOutboundBlocked === true || recovered.outboundBlocked;
            }
          }
        } catch {
          // Target run replay could not be read; keep pending recovery state instead of marking finished.
          replayTargetMissing = true;
          replayRetryable = true;
        }
      }

      // BW2: Never claim the `:charts` idempotency key before replay has completed (`found`).
      // Summary delivery still runs idempotently; charts and widgets are delivered together
      // once the full replay succeeds.
      const hasAutomationChartsOrWidgets =
        finishStatus === "completed" &&
        !replayTargetMissing &&
        !replayDenied &&
        Boolean(effectiveRunId) &&
        (autoCharts.length > 0 ||
          autoInitialSnapshots.length > 0 ||
          autoWidgets.length > 0);

      let chartsInFlight = false;
      let noticeRetryable = false;
      let finalizeRetryable = false;

      const deliverAutomationChartsForTarget = async (
        t: AutomationRunTargetRecord,
      ): Promise<boolean> => {
        if (!hasAutomationChartsOrWidgets || !effectiveRunId || !t.address) {
          return false;
        }
        const prefix = t.address.split(":", 1)[0]?.trim().toLowerCase() ?? "";
        const platform: ChannelPlatform | null =
          prefix === "feishu" || prefix === "discord" || prefix === "weixin"
            ? prefix
            : prefix === "wechat"
              ? "weixin"
              : null;
        if (!platform) return false;
        const chartRes = await deliverTurnChartsAndWidgets({
          backend: this.backend,
          adapters: this.adapters,
          webBaseUrl: this.webBaseUrl,
          userId,
          threadId,
          runId: effectiveRunId,
          platform,
          targetAddress: t.address,
          deliveryKey: `automation:${executionId}:${t.entry}:charts`,
          deliveryKind: "automation",
          executionId,
          outboundBlocked: autoOutboundBlocked,
          activityOrigin: "notification",
          charts: autoCharts,
          initialSnapshots: autoInitialSnapshots,
          widgets: autoWidgets,
          pendingReceipts: this.pendingChartReceipts,
        });
        if (chartRes.inFlight) {
          chartsInFlight = true;
        }
        return Boolean(
          chartRes.settled &&
            (chartRes.delivered ?? chartRes.sentImages + chartRes.sentLinks > 0),
        );
      };

      const hasPersonalIntegrationData = Boolean(params.hasPersonalIntegrationData);
      const dmRedirectOutcomeByPlatform = new Map<
        string,
        { ok: boolean; error: string | null }
      >();

      const redirectPersonalTargetToDmAndNotifyGroup = async (
        t: AutomationRunTargetRecord,
      ): Promise<AutomationRunTargetRecord> => {
        const plat = platformFromAddress(t.address);
        if (!plat || !t.address) {
          return {
            ...t,
            reached: false,
            via: null,
            error: "Cannot redirect personal calendar result: unsupported target platform.",
          };
        }
        const dmAddress = `${plat}:@me`;
        let dmOutcome = dmRedirectOutcomeByPlatform.get(plat);
        if (!dmOutcome) {
          let dmOk = false;
          let dmErr: string | null = null;
          if (truncatedFinalText.length > 0) {
            const dmRes = await this.deliveryService.executeDelivery({
              deliveryKey: `automation:${executionId}:${plat}:personal_dm`,
              kind: "automation",
              userId,
              threadId,
              executionId,
              target: dmAddress,
              text: truncatedFinalText,
            });
            dmOk = dmRes.status === "sent" || dmRes.status === "partial";
            if (!dmOk) {
              dmErr =
                dmRes.message ||
                "Failed to deliver personal calendar result to verified 1:1 DM.";
            } else {
              await deliverAutomationChartsForTarget({
                ...t,
                entry: `${plat}:personal_dm`,
                address: dmAddress,
              });
            }
          } else {
            const chartsOk = await deliverAutomationChartsForTarget({
              ...t,
              entry: `${plat}:personal_dm`,
              address: dmAddress,
            });
            dmOk = chartsOk;
            if (!dmOk) {
              dmErr = "Automation completed without deliverable personal content.";
            }
          }
          dmOutcome = { ok: dmOk, error: dmErr };
          dmRedirectOutcomeByPlatform.set(plat, dmOutcome);
        }

        if (!dmOutcome.ok) {
          return {
            ...t,
            reached: false,
            via: null,
            error:
              dmOutcome.error ||
              "Failed to deliver personal calendar result to verified 1:1 DM.",
          };
        }

        // Send ONLY the sanitized redirect notice to the group/channel (zero calendar text, zero charts/files).
        const noticeRes = await this.deliveryService.executeDelivery({
          deliveryKey: `automation:${executionId}:${t.entry}:personal_redirect_notice`,
          kind: "automation",
          userId,
          threadId,
          executionId,
          target: t.address,
          text: PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE,
        });
        if (noticeRes.status === "sent" || noticeRes.status === "partial") {
          return {
            ...t,
            address: noticeRes.address ?? t.address,
            reached: true,
            via: "fallback",
            error: null,
          };
        }
        return {
          ...t,
          reached: false,
          via: null,
          error:
            noticeRes.message ||
            "Personal calendar result sent to DM, but group redirect notice failed.",
        };
      };

      for (const t of targets) {
        if (!t.ok || !t.address) {
          results.push({
            ...t,
            reached: false,
            via: null,
            error: t.message ?? "Target could not be resolved.",
          });
          continue;
        }

        if (finishStatus === "completed") {
          const targetIsGroup = !isDmTargetAddress(t.address);
          if (hasPersonalIntegrationData && targetIsGroup) {
            results.push(await redirectPersonalTargetToDmAndNotifyGroup(t));
            continue;
          }

          if (t.agent_sent) {
            await deliverAutomationChartsForTarget(t);
            results.push({
              ...t,
              reached: true,
              via: "agent",
              error: null,
            });
            continue;
          }

          if (truncatedFinalText.length > 0) {
            const deliveryRes = await this.deliveryService.executeDelivery({
              deliveryKey: `automation:${executionId}:${t.entry}:summary`,
              kind: "automation",
              userId,
              threadId,
              executionId,
              target: t.address,
              text: truncatedFinalText,
            });

            if (
              deliveryRes.code === "personal_integration_private_only" &&
              targetIsGroup
            ) {
              results.push(await redirectPersonalTargetToDmAndNotifyGroup(t));
              continue;
            }

            if (
              deliveryRes.status === "sent" ||
              deliveryRes.status === "partial"
            ) {
              await deliverAutomationChartsForTarget({
                ...t,
                address: deliveryRes.address ?? t.address,
              });
              results.push({
                ...t,
                address: deliveryRes.address ?? t.address,
                reached: true,
                via: "fallback",
                error: null,
              });
            } else {
              results.push({
                ...t,
                reached: false,
                via: null,
                error: deliveryRes.message || "Failed to deliver automation summary.",
              });
            }
            continue;
          }

          const chartsDelivered = await deliverAutomationChartsForTarget(t);
          if (chartsDelivered) {
            results.push({
              ...t,
              reached: true,
              via: "fallback",
              error: null,
            });
            continue;
          }

          if (!replayDenied && params.strictDeliverableTextEnabled !== false) {
            const emptySummaryRes = await this.deliveryService.executeDelivery({
              deliveryKey: `automation:${executionId}:${t.entry}:summary`,
              kind: "automation",
              userId,
              threadId,
              executionId,
              target: t.address,
              text: AUTOMATION_EMPTY_AFTER_TOOLS_SUMMARY,
            });
            if (
              emptySummaryRes.status === "sent" ||
              emptySummaryRes.status === "partial"
            ) {
              results.push({
                ...t,
                address: emptySummaryRes.address ?? t.address,
                reached: true,
                via: "fallback",
                error: null,
              });
              continue;
            }
            results.push({
              ...t,
              reached: false,
              via: null,
              error:
                emptySummaryRes.message ||
                "Failed to deliver automation empty-summary notice.",
            });
            continue;
          }

          results.push({
            ...t,
            reached: false,
            via: null,
            error:
              "Target platform capability or replay permission denied; charts and widgets were not delivered.",
          });
          continue;
        }

        // `failed`, `stopped`, `interrupted`, `cancelled` -> send short notice
        const label = automationName ? `"${automationName}"` : "Automation";
        const noticeText = `${label} run ${finishStatus}.`;
        const noticeRes = await this.deliveryService.executeDelivery({
          deliveryKey: `automation:${executionId}:${t.entry}:notice`,
          kind: "automation",
          userId,
          threadId,
          executionId,
          target: t.address,
          text: noticeText,
        });

        if (noticeRes.status === "sent" || noticeRes.status === "partial") {
          results.push({
            ...t,
            address: noticeRes.address ?? t.address,
            reached: true,
            via: "notice",
            error: null,
          });
        } else {
          const isUnknownOrInFlight =
            noticeRes.status === "unknown" || noticeRes.code === "in_flight";
          const isRetryableCode =
            noticeRes.code === "unavailable" || noticeRes.code === "rate_limited";
          // Only return 503 / defer sealing when failure_notice_enabled is ON, retries remain,
          // and startup recovery is not observing an already-unknown/in_flight delivery key
          // (which will never resend on the same key and must seal).
          const isTransientNoticeFailure =
            params.failureNoticeEnabled === true &&
            params.forceSealNoticeFailure !== true &&
            (isRetryableCode || (!params.isRecovery && isUnknownOrInFlight));
          if (isTransientNoticeFailure) {
            noticeRetryable = true;
          }
          results.push({
            ...t,
            reached: false,
            via: null,
            error: noticeRes.message || "Failed to deliver automation status notice.",
          });
        }
      }

      if (!replayTargetMissing && !chartsInFlight && !noticeRetryable) {
        try {
          const finalized = await this.backend.finishAutomationRun(
            executionId,
            {
              status: finishStatus,
              thread_id: threadId,
              final_text: finalText,
              targets: results,
              mark_finished: true,
            },
            userId,
          );
          // If backend DB refused to mark finished (e.g. concurrent finisher still has
          // `:charts` in_flight and kept `finishing`), return retryable instead of 200.
          if (
            finalized.status === 200 &&
            finalized.data &&
            finalized.data.status !== "finished"
          ) {
            chartsInFlight = true;
          } else {
            this.clearPendingFinalization(executionId);
          }
        } catch (err) {
          if (isTransientFinishBackendError(err)) {
            finalizeRetryable = true;
            this.recordPendingFinalization(
              {
                executionId,
                userId,
                status: finishStatus,
                threadId,
                finalText,
                targets: results,
                failureNoticeEnabled: params.failureNoticeEnabled === true,
              },
              !params.isRecovery,
            );
          } else {
            throw err;
          }
        }
      }

      return {
        targets: results.map((r) => ({
          entry: r.entry,
          address: r.address,
          name: r.name,
          reached: Boolean(r.reached),
          via: r.via ?? null,
          error: r.error ?? null,
        })),
        replayPending: replayTargetMissing,
        chartsInFlight,
        noticeRetryable,
        finalizeRetryable,
        replayRetryable,
        replayHttpStatus,
      };
    } finally {
      if (acquiredHere) {
        this.releaseFinishExecutor(executionId, lockOwner);
      }
    }
  }

  // -------------------------------------------------------------------------
  // §3.3 POST /internal/failure-notices (leased claim_token delivery)
  // -------------------------------------------------------------------------
  async handleFailureNotice(rawBody: unknown): Promise<{
    status: number;
    data: DataTaskNotificationResponse;
  }> {
    const UUID_RE =
      /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
    const ALLOWED_KEYS = new Set(["target_receipt_id", "claim_token"]);
    const isPlainObj = (val: unknown): val is Record<string, unknown> =>
      typeof val === "object" && val !== null && !Array.isArray(val);
    const failedBody = (
      receiptId: string,
      code: string,
      message: string,
      status: DataTaskNotificationResponse["status"] = "failed",
    ): DataTaskNotificationResponse => ({
      ok: false,
      status,
      code,
      message,
      run_id: receiptId,
      target: "",
      platform: null,
      items_total: 0,
      items_sent: 0,
      items: [],
    });

    if (!isPlainObj(rawBody)) {
      return {
        status: 400,
        data: failedBody("", "invalid_request", "Request body must be a JSON object."),
      };
    }
    const extraKeys = Object.keys(rawBody).filter((k) => !ALLOWED_KEYS.has(k));
    if (extraKeys.length > 0) {
      return {
        status: 400,
        data: failedBody(
          typeof rawBody.target_receipt_id === "string" ? rawBody.target_receipt_id : "",
          "invalid_request",
          `Forbidden caller fields in failure notice request: ${extraKeys.join(", ")}`,
        ),
      };
    }
    const receiptId =
      typeof rawBody.target_receipt_id === "string"
        ? rawBody.target_receipt_id.trim().toLowerCase()
        : "";
    const claimToken =
      typeof rawBody.claim_token === "string"
        ? rawBody.claim_token.trim().toLowerCase()
        : "";
    if (!receiptId || !UUID_RE.test(receiptId) || !claimToken || !UUID_RE.test(claimToken)) {
      return {
        status: 400,
        data: failedBody(
          receiptId,
          "invalid_request",
          "target_receipt_id and claim_token must both be valid UUIDs.",
        ),
      };
    }
    if (!this.dataTaskNotifications) {
      return {
        status: 503,
        data: failedBody(
          receiptId,
          "unavailable",
          "Failure notice delivery loop is not configured on this gateway.",
        ),
      };
    }

    const tracker: ExecutionStateTracker = {
      claimedAnyItem: false,
      resolvedPlatform: null,
      itemsTotal: 0,
      itemsSent: 0,
      outcomes: [],
    };
    let captured:
      | { status: number; data: DataTaskNotificationResponse }
      | undefined;

    try {
      const queueOutcome = await this.failureNoticeQueue.enqueue(
        receiptId,
        async () => {
          if (typeof this.backend.authorizeFailureNoticePlan !== "function") {
            throw new Error(
              "BackendClient does not implement authorizeFailureNoticePlan",
            );
          }
          const rawPlan = await this.backend.authorizeFailureNoticePlan({
            target_receipt_id: receiptId,
            claim_token: claimToken,
          });
          const requested =
            isPlainObj(rawPlan) && typeof rawPlan.requested_target === "string"
              ? rawPlan.requested_target
              : "";
          captured = await this.dataTaskNotifications!.deliverAuthorizedPlan(
            receiptId,
            requested,
            tracker,
            {
              rawPlan,
              claimKind: "failure_notice",
              claimToken,
              liveCheckPurpose: "failure_notice",
            },
          );
        },
      );
      if (queueOutcome === "completed" && captured !== undefined) {
        return captured;
      }
      const uncertain = tracker.claimedAnyItem || tracker.itemsSent > 0;
      return {
        status: 200,
        data: {
          ok: false,
          status: uncertain ? "unknown" : "failed",
          code: uncertain ? "delivery_uncertain" : "unavailable",
          message: uncertain
            ? "Failure notice timed out after claiming delivery; state is uncertain."
            : "Failure notice timed out before claiming any item.",
          run_id: receiptId,
          target: "",
          platform: tracker.resolvedPlatform,
          items_total: tracker.itemsTotal,
          items_sent: tracker.itemsSent,
          items: [...tracker.outcomes],
        },
      };
    } catch (err) {
      if (isStaleGatewayEpochError(err)) {
        throw err;
      }
      const uncertain = tracker.claimedAnyItem || tracker.itemsSent > 0;
      const message =
        err instanceof Error && err.message
          ? err.message
          : uncertain
            ? "Backend communication failed after claiming delivery; state is uncertain."
            : "Backend communication failed before claiming delivery.";
      return {
        status: 200,
        data: {
          ok: false,
          status: uncertain ? "unknown" : "failed",
          code: uncertain ? "delivery_uncertain" : "unavailable",
          message,
          run_id: receiptId,
          target: "",
          platform: tracker.resolvedPlatform,
          items_total: tracker.itemsTotal,
          items_sent: tracker.itemsSent,
          items: [...tracker.outcomes],
        },
      };
    }
  }

  // -------------------------------------------------------------------------
  // Helpers
  // -------------------------------------------------------------------------
  /**
   * Queries `I-3 sessionCommand({ cmd: "workspace_list" })` (`src/dalton/database/channel_gateway.py:1390-1427`),
   * which invokes `_get_writable_workspace_names` (`src/server/services/channel_settings.py:352-400`)
   * and returns the user's owned workspaces plus colleague `rw` workspaces when colleague dispatch is enabled.
   */
  private async resolveWritableWorkspaceIds(
    userId: string,
    state: I4StateResponse,
  ): Promise<Set<string>> {
    const ids = new Set<string>();
    if (state.home_workspace_id) {
      ids.add(state.home_workspace_id);
    }
    try {
      const wsList = await this.backend.sessionCommand({
        cmd: "workspace_list",
        platform: "feishu",
        dalton_user_id: userId,
        chat_type: "dm",
        scope_key: "dm:targets",
        is_internal_query: true,
      });
      if (wsList.home_workspace_id) {
        ids.add(wsList.home_workspace_id);
      }
      for (const ws of wsList.workspaces ?? []) {
        if (ws?.workspace_id) {
          ids.add(ws.workspace_id);
        }
      }
    } catch {
      // Fallback to home_workspace_id if sessionCommand is unavailable
    }
    return ids;
  }

  private getAppConfig(
    state: I4StateResponse,
    platform: ChannelPlatform,
  ): {
    preferred: string | null;
    chats: Record<string, { workspace_id: string | null; name?: string | null }>;
    automation_output: Record<string, string>;
    agent_messages: { enabled: boolean; allowed: string[] };
  } {
    const raw = (state.settings?.apps?.[platform] ?? {}) as Record<string, unknown>;
    const preferred = typeof raw.preferred === "string" ? raw.preferred : null;
    const chats =
      raw.chats && typeof raw.chats === "object"
        ? (raw.chats as Record<string, { workspace_id: string | null; name?: string | null }>)
        : {};
    const automation_output =
      raw.automation_output && typeof raw.automation_output === "object"
        ? (raw.automation_output as Record<string, string>)
        : {};
    const rawMsg =
      raw.agent_messages && typeof raw.agent_messages === "object"
        ? (raw.agent_messages as Record<string, unknown>)
        : {};
    return {
      preferred,
      chats,
      automation_output,
      agent_messages: {
        enabled: rawMsg.enabled !== false,
        allowed: Array.isArray(rawMsg.allowed)
          ? rawMsg.allowed.filter((x): x is string => typeof x === "string")
          : [`${platform}:@me`],
      },
    };
  }

  private async collectAvailableChatsForPlatform(
    userId: string,
    platform: ChannelPlatform,
    platformUserId: string,
    platformUsername: string | null,
    state: I4StateResponse,
  ): Promise<{
    chats: AvailableChatItem[];
    complete: boolean;
    error: string | null;
  }> {
    const dmAddress = `${platform}:@me`;
    const dmItem: AvailableChatItem = {
      address: dmAddress,
      name: platformUsername
        ? `Direct Messages (${platformUsername})`
        : "Direct Messages",
      kind: "dm",
    };

    // WeChat and external users only ever get direct messages (`<platform>:@me`)
    if (platform === "weixin" || state.user_tier === "external") {
      return {
        chats: [dmItem],
        complete: true,
        error: null,
      };
    }

    const chatsMap = new Map<string, AvailableChatItem>();
    chatsMap.set(dmAddress, dmItem);

    const appCfg = this.getAppConfig(state, platform);
    // Include bindings from DB that belong to this user's chats or were bound by this user
    for (const b of state.chat_bindings ?? []) {
      if (
        b.platform === platform &&
        b.chat_address &&
        b.chat_address !== dmAddress &&
        (b.bound_by_user_id === userId ||
          Object.prototype.hasOwnProperty.call(appCfg.chats, b.chat_address))
      ) {
        chatsMap.set(b.chat_address, {
          address: b.chat_address,
          name: b.chat_name || b.chat_address,
          kind: platform === "discord" ? "channel" : "group",
        });
      }
    }

    const adapter = this.adapters.get(platform);
    let complete = true;
    let error: string | null = null;
    const viewableAddresses = new Set<string>();
    for (const binding of state.chat_bindings ?? []) {
      if (binding.platform === platform && binding.chat_address) {
        viewableAddresses.add(binding.chat_address);
      }
    }

    if (adapter && adapter.isConfigured() && adapter.isConnected()) {
      try {
        const live = await adapter.listAvailableChats({
          userId,
          platformUserId,
          userTier: state.user_tier,
          viewableAddresses,
        });
        complete = live.complete;
        error = live.error;
        for (const item of live.chats) {
          if (
            item.address &&
            canViewPlatformChat({
              userTier: state.user_tier,
              address: item.address,
              viewableAddresses,
            })
          ) {
            chatsMap.set(item.address, item);
          }
        }
      } catch (err) {
        complete = false;
        error = err instanceof Error ? err.message : String(err);
      }
    } else {
      complete = false;
      error = `The ${platform} adapter is not connected.`;
    }

    return {
      chats: Array.from(chatsMap.values()),
      complete,
      error,
    };
  }
}
