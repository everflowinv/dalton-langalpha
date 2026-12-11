/**
 * Feishu WebSocket long-connection monitor (`Lark.WSClient` + `Lark.EventDispatcher`)
 * and `FeishuChannelAdapter` (`ChannelAdapter` implementation).
 *
 * Adapted from `.agy/ref_openclaw_channels/feishu/dist/.setup/monitor.account-UbN1RhlP.mjs`
 * (lines 858–872, 5215–5309, 5343–5565, 5622–5760, 6228–6317).
 * License: MIT, © OpenClaw contributors.
 *
 * Design §4.2 row 4 (`src/channels/feishu/monitor.ts`):
 * - Uses Feishu `WSClient` long connection only (no webhook callback server).
 * - Deduplicates incoming events via `MemoryDedupeGuard` (`src/shared/dedupe.ts`).
 * - Serializes per-chat inbound handling via `createSequentialQueue` (`src/shared/keyed-queue.ts`).
 * - Excludes `FeishuStreamingSession` (streaming cards); best-effort processing reaction
 *   feedback (`Typing` / `OnIt` / `CrossMark`) runs in memory via `beginProcessingFeedback`.
 */

import type * as Lark from "@larksuiteoapi/node-sdk";
import type { BackendClient } from "../../backend-client.js";
import {
  createMemoryDedupe,
  type MemoryDedupeGuard,
} from "../../shared/dedupe.js";
import {
  createSequentialQueue,
  type SequentialQueue,
} from "../../shared/keyed-queue.js";
import {
  createSubsystemLogger,
  type SubsystemLogger,
} from "../../shared/logger.js";
import {
  type InboundAttachmentDescriptor,
  type InboundChannelEvent,
} from "../../types.js";
import {
  type ApprovalResumeClaimEvent,
  type AvailableChatsResult,
  type ChannelAdapter,
  ChannelDeliveryError,
  type CheckTargetLiveResult,
  type DownloadedAttachment,
  type PatchApprovalCardTerminalOptions,
  type PatchApprovalCardTerminalResult,
  type ProcessingFeedbackContext,
  type ProcessingFeedbackHandle,
  type ProcessingFeedbackOutcome,
  type SendApprovalCardOptions,
  type SendApprovalCardResult,
  type SendCardImageInput,
  type SendCardOptions,
  type SendCardResult,
  type SendFileOptions,
  type SendFileResult,
  type SendTextChunkOptions,
  type SendTextChunkResult,
} from "../adapter.js";
import {
  buildFeishuCardActionErrorToast,
  FeishuCardActionController,
  type FeishuCardActionResponse,
} from "./card_action.js";
import {
  createEventDispatcher,
  createFeishuClient,
  createFeishuWSClient,
  type FeishuCredentials,
  type FeishuDomain,
  type FeishuWSClientOptions,
} from "./client.js";
import {
  assertFeishuChatMember,
  getChatInfo,
  listFeishuDirectoryGroupsDetailed,
  MAX_FEISHU_DIRECTORY_PAGES,
} from "./directory.js";
import {
  assertFeishuCardWithinEnvelope,
  buildFeishuApprovalCard,
  chunkFeishuOutboundText,
  chunkFeishuPostMarkdown,
  chunkFeishuTextMessage,
  shouldUseFeishuCard,
} from "./format.js";
import { normalizeFeishuCard } from "./card-normalize.js";
import {
  hasUnresolvedGroupMention,
  parseFeishuInboundEvent,
  resolveFeishuMessageDedupeKey,
} from "./inbound-parse.js";
import {
  downloadMessageResourceStreamFeishu,
  FEISHU_MAX_INBOUND_BYTES,
  sendMediaFeishu,
  uploadImageFeishu,
} from "./media.js";
import { probeFeishu } from "./probe.js";
import {
  addFeishuReaction,
  FEISHU_FAILED_EMOJI_TYPE,
  FEISHU_PROCESSING_EMOJI_FALLBACK_TYPE,
  FEISHU_PROCESSING_EMOJI_TYPE,
  getMessageFeishu,
  removeFeishuReaction,
  sendCardFeishu,
  sendMessageFeishu,
  sendStructuredCardFeishu,
  sendTextMessageFeishu,
} from "./send.js";
import {
  buildDaltonFeishuThreadScopeKey,
  normalizeFeishuTarget,
  resolveDaltonOutboundTarget,
  stripFeishuProviderPrefix,
} from "./targets.js";

export interface FeishuWSClientLike {
  start(params: { eventDispatcher: Lark.EventDispatcher }): Promise<void> | void;
  close?(params?: { force?: boolean }): void;
  getConnectionStatus?(): {
    state?: "idle" | "connecting" | "connected" | "reconnecting" | "failed";
    reconnectAttempts?: number;
  };
}

export interface MonitorFeishuWebSocketOptions {
  creds: FeishuCredentials;
  botOpenId?: string;
  resolveBotOpenId?: () => Promise<string | undefined>;
  /** Fast filter / topic-followup resolution before heavy message fetch or I-1. */
  resolveGroupFollowupTopic?: (event: InboundChannelEvent) => Promise<boolean>;
  client?: Lark.Client;
  onEvent: (event: InboundChannelEvent) => Promise<void>;
  /** Handler for Feishu `card.action.trigger` interactive card button callbacks. */
  onCardAction?: (
    rawPayload: unknown,
  ) => Promise<FeishuCardActionResponse | void>;
  /** Thin forwarding hook for `auth.user_access_token.revoked_v4` personal integration revocations. */
  onTokenRevoked?: (rawPayload: unknown) => Promise<void>;
  dedupe?: MemoryDedupeGuard;
  queue?: SequentialQueue;
  logger?: SubsystemLogger;
  wsClientFactory?: (creds: FeishuWSClientOptions) => FeishuWSClientLike;
  eventDispatcherFactory?: (
    creds: Pick<FeishuCredentials, "encryptKey" | "verificationToken">,
  ) => Lark.EventDispatcher;
}

export interface MonitorFeishuWebSocketHandle {
  wsClient: FeishuWSClientLike;
  eventDispatcher: Lark.EventDispatcher;
  isConnected(): boolean;
  dispatchRawEvent(rawPayload: unknown): Promise<void>;
  dispatchRawBotMenuEvent(rawPayload: unknown): Promise<void>;
  stop(): Promise<void>;
}

export const FEISHU_BOT_MENU_KEY_COMMANDS: Readonly<Record<string, string>> = {
  "dalton:menu:main": "/main",
  "dalton:menu:workspace": "/workspace",
  "dalton:menu:new": "/new",
  "dalton:menu:stop": "/stop",
};

/**
 * Parses a Feishu `application.bot.menu_v6` custom menu click payload into a
 * synthetic DM `InboundChannelEvent` carrying idempotent `messageId = menu:<event_id>`.
 */
export function parseFeishuBotMenuEvent(
  rawPayload: unknown,
): InboundChannelEvent | null {
  if (!isRecord(rawPayload)) {
    return null;
  }
  const headerObj = isRecord(rawPayload.header) ? rawPayload.header : undefined;
  const eventObj = isRecord(rawPayload.event) ? rawPayload.event : rawPayload;
  const rawEventKey =
    typeof eventObj.event_key === "string"
      ? eventObj.event_key.trim()
      : typeof rawPayload.event_key === "string"
        ? rawPayload.event_key.trim()
        : "";
  const commandText = FEISHU_BOT_MENU_KEY_COMMANDS[rawEventKey];
  if (!commandText) {
    return null;
  }

  const operatorObj = isRecord(eventObj.operator) ? eventObj.operator : undefined;
  const operatorIdObj = isRecord(operatorObj?.operator_id)
    ? operatorObj.operator_id
    : undefined;
  const operatorOpenId =
    typeof operatorIdObj?.open_id === "string"
      ? operatorIdObj.open_id.trim()
      : "";
  if (!operatorOpenId) {
    return null;
  }

  const eventId =
    (typeof rawPayload.event_id === "string" && rawPayload.event_id.trim()) ||
    (typeof headerObj?.event_id === "string" && headerObj.event_id.trim()) ||
    (typeof eventObj.event_id === "string" && eventObj.event_id.trim()) ||
    (typeof rawPayload.uuid === "string" && rawPayload.uuid.trim()) ||
    "";
  if (!eventId) {
    return null;
  }

  const tenantKey =
    (typeof rawPayload.tenant_key === "string" && rawPayload.tenant_key.trim()) ||
    (typeof headerObj?.tenant_key === "string" && headerObj.tenant_key.trim()) ||
    undefined;
  const operatorName =
    typeof operatorObj?.operator_name === "string" &&
    operatorObj.operator_name.trim()
      ? operatorObj.operator_name.trim()
      : undefined;
  const rawTimestamp = eventObj.timestamp ?? rawPayload.timestamp;
  const timestamp =
    typeof rawTimestamp === "number" || typeof rawTimestamp === "string"
      ? rawTimestamp
      : undefined;

  return {
    platform: "feishu",
    platformUserId: operatorOpenId,
    ...(operatorName ? { platformUsername: operatorName } : {}),
    ...(tenantKey ? { platformTenantKey: tenantKey } : {}),
    chatType: "dm",
    chatAddress: "feishu:@me",
    chatId: "",
    threadScopeKey: `dm:${operatorOpenId}`,
    messageId: `menu:${eventId}`,
    text: commandText,
    commandText,
    rawPayload: {
      feishu_menu_event: true,
      event_id: eventId,
      event_key: rawEventKey,
      operator_open_id: operatorOpenId,
      ...(timestamp !== undefined ? { timestamp } : {}),
    },
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function extractRawMessageMeta(rawPayload: unknown): {
  chatType?: string;
  messageType?: string;
} {
  if (!isRecord(rawPayload)) {
    return {};
  }
  const eventObj = isRecord(rawPayload.event) ? rawPayload.event : rawPayload;
  const messageObj = isRecord(eventObj.message) ? eventObj.message : undefined;
  const chatType =
    typeof messageObj?.chat_type === "string"
      ? messageObj.chat_type.trim().toLowerCase()
      : undefined;
  const messageType =
    typeof messageObj?.message_type === "string"
      ? messageObj.message_type.trim().toLowerCase()
      : typeof messageObj?.msg_type === "string"
        ? messageObj.msg_type.trim().toLowerCase()
        : undefined;
  return { chatType, messageType };
}

function extractRawQueueKey(rawPayload: unknown): string {
  if (!isRecord(rawPayload)) {
    return "__default__";
  }
  const eventObj = isRecord(rawPayload.event) ? rawPayload.event : rawPayload;
  const messageObj = isRecord(eventObj.message) ? eventObj.message : undefined;
  const senderObj = isRecord(eventObj.sender) ? eventObj.sender : undefined;
  const senderIdObj = isRecord(senderObj?.sender_id)
    ? senderObj.sender_id
    : undefined;
  const chatId =
    typeof messageObj?.chat_id === "string" ? messageObj.chat_id.trim() : "";
  const senderOpenId =
    (typeof senderIdObj?.open_id === "string" && senderIdObj.open_id.trim()) ||
    (typeof senderIdObj?.user_id === "string" && senderIdObj.user_id.trim()) ||
    "";
  const messageId =
    typeof messageObj?.message_id === "string"
      ? messageObj.message_id.trim()
      : "";
  if (!chatId || !senderOpenId) {
    return messageId ? `raw:${messageId}` : "__default__";
  }
  const rawChatType =
    typeof messageObj?.chat_type === "string"
      ? messageObj.chat_type.trim().toLowerCase()
      : "p2p";
  const threadId =
    typeof messageObj?.thread_id === "string" ? messageObj.thread_id : undefined;
  return buildDaltonFeishuThreadScopeKey({
    chatType:
      rawChatType === "p2p" || rawChatType === "private" || rawChatType === "dm"
        ? "p2p"
        : "group",
    chatId,
    senderOpenId,
    threadId,
  });
}

export async function monitorWebSocket(
  options: MonitorFeishuWebSocketOptions,
): Promise<MonitorFeishuWebSocketHandle> {
  const logger = options.logger ?? createSubsystemLogger("feishu/monitor");
  const dedupe = options.dedupe ?? createMemoryDedupe();
  const queue = options.queue ?? createSequentialQueue();
  let currentBotOpenId = options.botOpenId?.trim() || undefined;
  let wsConnected = false;
  let stopped = false;

  const wsClient = (options.wsClientFactory ?? createFeishuWSClient)({
    ...options.creds,
    logger,
    onReady: () => {
      if (!stopped) {
        wsConnected = true;
      }
    },
    onReconnected: () => {
      if (!stopped) {
        wsConnected = true;
      }
    },
    onReconnecting: () => {
      wsConnected = false;
    },
    onError: () => {
      wsConnected = false;
    },
  });
  const eventDispatcher = (
    options.eventDispatcherFactory ?? createEventDispatcher
  )({
    encryptKey: options.creds.encryptKey,
    verificationToken: options.creds.verificationToken,
  });

  const dispatchRawEvent = async (rawPayload: unknown): Promise<void> => {
    const dedupeKey = resolveFeishuMessageDedupeKey(
      rawPayload,
      options.creds.accountId,
    );
    if (dedupeKey && dedupe.peek(dedupeKey)) {
      logger.debug("Skipping duplicate Feishu inbound message", { dedupeKey });
      return;
    }

    const queueKey = extractRawQueueKey(rawPayload);
    await queue.enqueue(queueKey, async () => {
      if (dedupeKey && dedupe.peek(dedupeKey)) {
        return;
      }
      const { chatType, messageType } = extractRawMessageMeta(rawPayload);
      const isGroupChat =
        chatType !== undefined &&
        chatType !== "p2p" &&
        chatType !== "private" &&
        chatType !== "dm";
      if (!currentBotOpenId && isGroupChat && options.resolveBotOpenId) {
        currentBotOpenId = await options.resolveBotOpenId();
      }
      const parsed = parseFeishuInboundEvent(rawPayload, {
        botOpenId: currentBotOpenId,
      });
      if (!parsed) {
        return;
      }
      if (hasUnresolvedGroupMention(rawPayload, currentBotOpenId)) {
        if (dedupeKey) {
          dedupe.delete(dedupeKey);
        }
        throw new Error(
          "Feishu bot identity is not resolved; a group message with structured mentions cannot be classified yet",
        );
      }
      if (parsed.chatType === "group" && !parsed.isGroupTrigger) {
        const followupAllowed = options.resolveGroupFollowupTopic
          ? await options.resolveGroupFollowupTopic(parsed)
          : false;
        if (!followupAllowed) {
          return;
        }
      }
      if (
        messageType === "merge_forward" &&
        options.client &&
        parsed.text === "[Merged and Forwarded Message]"
      ) {
        const fetched = await getMessageFeishu(options.client, {
          messageId: parsed.messageId,
        });
        if (fetched?.content) {
          parsed.text = fetched.content;
        }
      }

      try {
        await options.onEvent(parsed);
        if (dedupeKey) {
          dedupe.record(dedupeKey);
        }
      } catch (err) {
        if (dedupeKey) {
          dedupe.delete(dedupeKey);
        }
        logger.error("Feishu inbound handler error", {
          messageId: parsed.messageId,
          threadScopeKey: parsed.threadScopeKey,
          error: err,
        });
        throw err;
      }
    });
  };

  const dispatchRawBotMenuEvent = async (rawPayload: unknown): Promise<void> => {
    const parsed = parseFeishuBotMenuEvent(rawPayload);
    if (!parsed) {
      logger.debug("Ignoring unrecognized or incomplete Feishu bot menu event");
      return;
    }
    const accountScope = options.creds.accountId?.trim() || "default";
    const dedupeKey = `feishu:${accountScope}:${parsed.messageId}`;
    if (dedupe.peek(dedupeKey)) {
      logger.debug("Skipping duplicate Feishu bot menu event", { dedupeKey });
      return;
    }
    await queue.enqueue(parsed.threadScopeKey, async () => {
      if (dedupe.peek(dedupeKey)) {
        return;
      }
      try {
        await options.onEvent(parsed);
        dedupe.record(dedupeKey);
      } catch (err) {
        dedupe.delete(dedupeKey);
        logger.error("Feishu bot menu handler error", {
          messageId: parsed.messageId,
          threadScopeKey: parsed.threadScopeKey,
          error: err,
        });
        throw err;
      }
    });
  };

  const handleCardActionTrigger = async (
    rawPayload: unknown,
  ): Promise<FeishuCardActionResponse | void> => {
    if (!options.onCardAction) {
      return undefined;
    }
    try {
      return await options.onCardAction(rawPayload);
    } catch (err) {
      logger.error("Feishu card action handler error", { error: err });
      return buildFeishuCardActionErrorToast();
    }
  };

  eventDispatcher.register({
    "im.message.receive_v1": async (data: unknown) => {
      await dispatchRawEvent(data);
    },
    "application.bot.menu_v6": async (data: unknown) => {
      await dispatchRawBotMenuEvent(data);
    },
    "card.action.trigger": async (data: unknown) => {
      return await handleCardActionTrigger(data);
    },
    "auth.user_access_token.revoked_v4": async (data: unknown) => {
      if (options.onTokenRevoked) {
        await options.onTokenRevoked(data);
      }
    },
  });

  await wsClient.start({ eventDispatcher });
  wsConnected = true;

  return {
    wsClient,
    eventDispatcher,
    isConnected: () => {
      if (stopped) {
        return false;
      }
      if (typeof wsClient.getConnectionStatus === "function") {
        const status = wsClient.getConnectionStatus();
        if (status && typeof status.state === "string") {
          return status.state === "connected";
        }
      }
      return wsConnected;
    },
    dispatchRawEvent,
    dispatchRawBotMenuEvent,
    stop: async () => {
      stopped = true;
      wsConnected = false;
      try {
        wsClient.close?.({ force: true });
      } catch (err) {
        logger.warn("Error closing Feishu WSClient", { error: err });
      }
    },
  };
}

export interface FeishuChannelAdapterOptions {
  appId?: string;
  appSecret?: string;
  domain?: FeishuDomain;
  encryptKey?: string;
  verificationToken?: string;
  botOpenId?: string;
  outgoingOnly?: boolean;
  maxChunkChars?: number;
  client?: Lark.Client;
  clientFactory?: (creds: FeishuCredentials) => Lark.Client;
  wsClientFactory?: (creds: FeishuWSClientOptions) => FeishuWSClientLike;
  eventDispatcherFactory?: (
    creds: Pick<FeishuCredentials, "encryptKey" | "verificationToken">,
  ) => Lark.EventDispatcher;
  dedupeTtlMs?: number;
  queueTaskTimeoutMs?: number;
  logger?: SubsystemLogger;
  /** Primary processing reaction emoji type (default `FEISHU_PROCESSING_EMOJI_TYPE` = `"Typing"`). */
  processingEmojiType?: string;
  /** Fallback emoji type if the primary type is rejected as unavailable (default `"OnIt"`). */
  processingEmojiFallbackType?: string;
  /** Terminal failure emoji type added when delivery fails completely (default `"CrossMark"`). */
  failedEmojiType?: string;
}

function collectFeishuCardPlaceholderPaths(node: unknown, out: string[]): void {
  if (!node || typeof node !== "object") {
    return;
  }
  if (Array.isArray(node)) {
    for (const item of node) {
      collectFeishuCardPlaceholderPaths(item, out);
    }
    return;
  }
  const rec = node as Record<string, unknown>;
  if (rec.tag === "__img__") {
    out.push(typeof rec.path === "string" ? rec.path.trim() : "");
    return;
  }
  for (const val of Object.values(rec)) {
    collectFeishuCardPlaceholderPaths(val, out);
  }
}

function replaceFeishuCardPlaceholdersInPlace(
  node: unknown,
  uploadedKeys: ReadonlyMap<string, string>,
): unknown {
  if (!node || typeof node !== "object") {
    return node;
  }
  if (Array.isArray(node)) {
    for (let i = 0; i < node.length; i += 1) {
      node[i] = replaceFeishuCardPlaceholdersInPlace(node[i], uploadedKeys);
    }
    return node;
  }
  const rec = node as Record<string, unknown>;
  if (rec.tag === "__img__") {
    const ph = typeof rec.path === "string" ? rec.path.trim() : "";
    const imageKey = uploadedKeys.get(ph);
    if (!ph || !imageKey) {
      throw new ChannelDeliveryError(
        `Unresolved __img__ placeholder in Feishu Card 2.0: "${ph}"`,
        { outcome: "failed", code: "not_allowed" },
      );
    }
    const rawAlt = rec.alt;
    const altObj =
      rawAlt && typeof rawAlt === "object" && !Array.isArray(rawAlt)
        ? structuredClone(rawAlt as Record<string, unknown>)
        : {
            tag: "plain_text",
            content: typeof rawAlt === "string" ? rawAlt : "",
          };
    return {
      tag: "img",
      img_key: imageKey,
      alt: altObj,
      mode: "fit_horizontal",
      preview: true,
    };
  }
  for (const [k, v] of Object.entries(rec)) {
    if (v && typeof v === "object") {
      rec[k] = replaceFeishuCardPlaceholdersInPlace(v, uploadedKeys);
    }
  }
  return rec;
}

export class FeishuChannelAdapter implements ChannelAdapter {
  readonly platform = "feishu" as const;
  readonly maxChunkChars: number;

  private readonly appId: string;
  private readonly appSecret: string;
  private readonly domain?: FeishuDomain;
  private readonly encryptKey?: string;
  private readonly verificationToken?: string;
  private readonly outgoingOnly: boolean;
  private botOpenId?: string;
  private clientInstance?: Lark.Client;
  private readonly clientFactory?: (creds: FeishuCredentials) => Lark.Client;
  private readonly wsClientFactory?: (
    creds: FeishuWSClientOptions,
  ) => FeishuWSClientLike;
  private readonly eventDispatcherFactory?: (
    creds: Pick<FeishuCredentials, "encryptKey" | "verificationToken">,
  ) => Lark.EventDispatcher;
  private readonly dedupe: MemoryDedupeGuard;
  private readonly queue: SequentialQueue;
  private readonly logger: SubsystemLogger;
  private readonly processingEmojiType: string;
  private readonly processingEmojiFallbackType: string;
  private readonly failedEmojiType: string;
  private readonly handlers: Array<(event: InboundChannelEvent) => Promise<void>> =
    [];
  private monitorHandle: MonitorFeishuWebSocketHandle | null = null;
  private connected = false;
  private backendClient?: BackendClient;
  private readonly cardActionController: FeishuCardActionController;
  private readonly positiveTopicCache = new Map<
    string,
    {
      canonicalScopeKey: string;
      initiatorPlatformUserId: string;
      rootMessageId?: string | null;
    }
  >();
  private readonly negativeTopicCache = new Map<string, number>();
  private static readonly MAX_TOPIC_CACHE_ENTRIES = 2_000;
  private static readonly NEGATIVE_TOPIC_TTL_MS = 5 * 60 * 1000;

  constructor(options: FeishuChannelAdapterOptions = {}) {
    this.appId = options.appId?.trim() ?? "";
    this.appSecret = options.appSecret?.trim() ?? "";
    this.domain = options.domain;
    this.encryptKey = options.encryptKey;
    this.verificationToken = options.verificationToken;
    this.outgoingOnly = options.outgoingOnly ?? false;
    this.botOpenId = options.botOpenId?.trim() || undefined;
    this.maxChunkChars = options.maxChunkChars ?? 4000;
    this.clientInstance = options.client;
    this.clientFactory = options.clientFactory;
    this.wsClientFactory = options.wsClientFactory;
    this.eventDispatcherFactory = options.eventDispatcherFactory;
    this.logger = options.logger ?? createSubsystemLogger("feishu");
    this.processingEmojiType =
      options.processingEmojiType?.trim() || FEISHU_PROCESSING_EMOJI_TYPE;
    this.processingEmojiFallbackType =
      options.processingEmojiFallbackType?.trim() ||
      FEISHU_PROCESSING_EMOJI_FALLBACK_TYPE;
    this.failedEmojiType =
      options.failedEmojiType?.trim() || FEISHU_FAILED_EMOJI_TYPE;
    this.dedupe = createMemoryDedupe({ ttlMs: options.dedupeTtlMs });
    this.queue = createSequentialQueue({
      taskTimeoutMs: options.queueTaskTimeoutMs,
    });
    this.cardActionController = new FeishuCardActionController({
      getClient: () => this.getClient(),
      getBackendClient: () => this.backendClient,
      logger: this.logger,
    });
  }

  isConfigured(): boolean {
    return Boolean(this.appId && this.appSecret);
  }

  getActiveAppId(): string | undefined {
    const cleaned = this.appId.trim();
    return cleaned || undefined;
  }

  isConnected(): boolean {
    if (!this.connected || !this.monitorHandle) {
      return false;
    }
    return this.monitorHandle.isConnected();
  }

  isReadyForOutbound(): boolean {
    if (!this.isConfigured()) {
      return false;
    }
    return this.outgoingOnly ? true : this.isConnected();
  }

  getBotOpenId(): string | undefined {
    return this.botOpenId;
  }

  setBackendClient(client: BackendClient): void {
    this.backendClient = client;
  }

  recordBotTopic(info: {
    chatAddress: string;
    externalTopicId: string;
    canonicalScopeKey: string;
    initiatorPlatformUserId: string;
    rootMessageId?: string | null;
  }): void {
    const key = `${info.chatAddress.trim()}::${info.externalTopicId.trim()}`;
    if (!info.chatAddress.trim() || !info.externalTopicId.trim()) {
      return;
    }
    this.negativeTopicCache.delete(key);
    this.positiveTopicCache.delete(key);
    if (
      this.positiveTopicCache.size >=
      FeishuChannelAdapter.MAX_TOPIC_CACHE_ENTRIES
    ) {
      const oldest = this.positiveTopicCache.keys().next().value;
      if (oldest !== undefined) {
        this.positiveTopicCache.delete(oldest);
      }
    }
    this.positiveTopicCache.set(key, {
      canonicalScopeKey: info.canonicalScopeKey.trim(),
      initiatorPlatformUserId: info.initiatorPlatformUserId.trim(),
      ...(info.rootMessageId?.trim()
        ? { rootMessageId: info.rootMessageId.trim() }
        : {}),
    });
  }

  private setNegativeTopicCache(key: string): void {
    this.negativeTopicCache.delete(key);
    if (
      this.negativeTopicCache.size >=
      FeishuChannelAdapter.MAX_TOPIC_CACHE_ENTRIES
    ) {
      const oldest = this.negativeTopicCache.keys().next().value;
      if (oldest !== undefined) {
        this.negativeTopicCache.delete(oldest);
      }
    }
    this.negativeTopicCache.set(
      key,
      Date.now() + FeishuChannelAdapter.NEGATIVE_TOPIC_TTL_MS,
    );
  }

  private async resolveGroupFollowupTopic(
    event: InboundChannelEvent,
  ): Promise<boolean> {
    if (event.chatType !== "group" || event.isGroupTrigger) {
      return true;
    }
    const extTopicId = event.externalTopicId?.trim();
    if (!extTopicId) {
      // Main-chat unmentioned message (including quoted reply with only root_id) -> drop in memory.
      return false;
    }
    const key = `${event.chatAddress}::${extTopicId}`;
    const pos = this.positiveTopicCache.get(key);
    if (pos) {
      if (pos.initiatorPlatformUserId === event.platformUserId) {
        event.threadScopeKey = pos.canonicalScopeKey;
        if (!event.rootMessageId && pos.rootMessageId) {
          event.rootMessageId = pos.rootMessageId;
        }
        event.isGroupTrigger = true;
        return true;
      }
      return false;
    }
    const negExp = this.negativeTopicCache.get(key);
    if (negExp !== undefined) {
      if (negExp > Date.now()) {
        return false;
      }
      this.negativeTopicCache.delete(key);
    }
    if (!this.backendClient?.lookupBotTopic) {
      return false;
    }
    try {
      const res = await this.backendClient.lookupBotTopic({
        platform: "feishu",
        chat_address: event.chatAddress,
        match_mode: "inbound_followup",
        external_topic_id: extTopicId,
        ...(event.rootMessageId ? { root_message_id: event.rootMessageId } : {}),
        ...(event.platformUserId
          ? { initiator_platform_user_id: event.platformUserId }
          : {}),
      });
      if (
        res.found &&
        res.status === "confirmed" &&
        res.canonical_scope_key &&
        res.initiator_platform_user_id
      ) {
        this.recordBotTopic({
          chatAddress: event.chatAddress,
          externalTopicId: extTopicId,
          canonicalScopeKey: res.canonical_scope_key,
          initiatorPlatformUserId: res.initiator_platform_user_id,
          rootMessageId: res.root_message_id ?? null,
        });
        if (res.initiator_platform_user_id === event.platformUserId) {
          event.threadScopeKey = res.canonical_scope_key;
          if (!event.rootMessageId && res.root_message_id) {
            event.rootMessageId = res.root_message_id;
          }
          event.isGroupTrigger = true;
          return true;
        }
        return false;
      }
      let hadUnresolvedPending = false;
      if (
        !res.found &&
        Array.isArray(res.pending_candidates) &&
        res.pending_candidates.length > 0
      ) {
        let client: Lark.Client | null = null;
        if (this.isConfigured()) {
          try {
            client = this.getClient();
          } catch {
            client = null;
          }
        }
        for (const cand of res.pending_candidates) {
          const replyId = cand.first_reply_message_id?.trim();
          const scopeKey = cand.canonical_scope_key?.trim();
          const initiatorId = cand.initiator_platform_user_id?.trim();
          if (!replyId || !scopeKey || !initiatorId) {
            continue;
          }
          let fetchedThreadId: string | null = null;
          if (client) {
            try {
              const fetched = await getMessageFeishu(client, {
                messageId: replyId,
              });
              fetchedThreadId = fetched?.threadId?.trim() || null;
            } catch (fetchErr) {
              this.logger.warn(
                "Feishu getMessageFeishu failed while confirming pending topic reply",
                {
                  chatAddress: event.chatAddress,
                  externalTopicId: extTopicId,
                  firstReplyMessageId: replyId,
                  error: fetchErr,
                },
              );
            }
          }
          let matched = false;
          if (fetchedThreadId) {
            if (fetchedThreadId !== extTopicId) {
              continue;
            }
            matched = true;
          } else if (
            event.rootMessageId &&
            cand.root_message_id &&
            event.rootMessageId === cand.root_message_id
          ) {
            matched = true;
          } else {
            hadUnresolvedPending = true;
            continue;
          }
          if (matched) {
            this.recordBotTopic({
              chatAddress: event.chatAddress,
              externalTopicId: extTopicId,
              canonicalScopeKey: scopeKey,
              initiatorPlatformUserId: initiatorId,
              rootMessageId: cand.root_message_id ?? event.rootMessageId ?? null,
            });
            if (initiatorId === event.platformUserId) {
              event.threadScopeKey = scopeKey;
              if (!event.rootMessageId && cand.root_message_id) {
                event.rootMessageId = cand.root_message_id;
              }
              event.isGroupTrigger = true;
              return true;
            }
            return false;
          }
        }
      }
      if (res.pending_candidates_truncated) {
        this.logger.warn(
          "Feishu pending bot topic candidates were truncated; skipping negative cache",
          {
            chatAddress: event.chatAddress,
            externalTopicId: extTopicId,
          },
        );
      }
      if (!res.found && !hadUnresolvedPending && !res.pending_candidates_truncated) {
        this.setNegativeTopicCache(key);
      }
      return false;
    } catch (err) {
      this.logger.warn("Feishu bot topic lookup failed; dropping unmentioned topic message", {
        chatAddress: event.chatAddress,
        externalTopicId: extTopicId,
        error: err,
      });
      return false;
    }
  }

  private getClient(): Lark.Client {
    if (this.clientInstance) {
      return this.clientInstance;
    }
    if (!this.isConfigured()) {
      throw new ChannelDeliveryError("Feishu adapter is not configured", {
        outcome: "failed",
        code: "unavailable",
      });
    }
    const creds: FeishuCredentials = {
      appId: this.appId,
      appSecret: this.appSecret,
      domain: this.domain,
      encryptKey: this.encryptKey,
      verificationToken: this.verificationToken,
      logger: this.logger,
    };
    this.clientInstance = this.clientFactory
      ? this.clientFactory(creds)
      : createFeishuClient(creds);
    return this.clientInstance;
  }

  private async ensureBotOpenId(): Promise<string | undefined> {
    if (this.botOpenId) {
      return this.botOpenId;
    }
    if (!this.isConfigured()) {
      return undefined;
    }
    const creds: FeishuCredentials = {
      appId: this.appId,
      appSecret: this.appSecret,
      domain: this.domain,
      encryptKey: this.encryptKey,
      verificationToken: this.verificationToken,
      logger: this.logger,
    };
    const probe = await probeFeishu(creds, {
      client: this.clientInstance,
      skipCache: true,
      forceRefresh: true,
    });
    if (probe.ok && probe.botOpenId) {
      this.botOpenId = probe.botOpenId;
      return this.botOpenId;
    }
    if (!probe.ok) {
      this.logger.warn("Feishu bot probe did not return botOpenId", {
        error: probe.error,
      });
    }
    return undefined;
  }

  async start(): Promise<void> {
    if (!this.isConfigured() || this.outgoingOnly) {
      return;
    }
    if (this.connected) {
      return;
    }

    const creds: FeishuCredentials = {
      appId: this.appId,
      appSecret: this.appSecret,
      domain: this.domain,
      encryptKey: this.encryptKey,
      verificationToken: this.verificationToken,
      logger: this.logger,
    };

    if (!this.botOpenId) {
      await this.ensureBotOpenId();
    }

    this.monitorHandle = await monitorWebSocket({
      creds,
      botOpenId: this.botOpenId,
      resolveBotOpenId: () => this.ensureBotOpenId(),
      resolveGroupFollowupTopic: (event) => this.resolveGroupFollowupTopic(event),
      client: this.clientInstance ?? (this.isConfigured() ? this.getClient() : undefined),
      dedupe: this.dedupe,
      queue: this.queue,
      logger: this.logger,
      wsClientFactory: this.wsClientFactory,
      eventDispatcherFactory: this.eventDispatcherFactory,
      onEvent: async (event) => {
        if (event.platformUsername) {
          this.cardActionController.rememberUserName(
            event.platformUserId,
            event.platformUsername,
          );
        }
        for (const handler of this.handlers) {
          await handler(event);
        }
      },
      onCardAction: async (rawPayload) => {
        return await this.cardActionController.handleCardAction(rawPayload);
      },
      onTokenRevoked: async (data) => {
        await this.forwardTokenRevokedEvent(data);
      },
    });

    this.connected = true;
  }

  private async forwardTokenRevokedEvent(rawPayload: unknown): Promise<void> {
    if (!this.backendClient?.forwardFeishuRevokedEvent) {
      return;
    }
    const base = isRecord(rawPayload) ? { ...rawPayload } : {};
    if (this.appId && !base.app_id && !(isRecord(base.header) && base.header.app_id)) {
      base.app_id = this.appId;
    }
    if (!base.event_type && !(isRecord(base.header) && base.header.event_type)) {
      base.event_type = "auth.user_access_token.revoked_v4";
    }
    await this.backendClient.forwardFeishuRevokedEvent(base);
  }

  async stop(): Promise<void> {
    if (this.monitorHandle) {
      await this.monitorHandle.stop();
      this.monitorHandle = null;
    }
    this.connected = false;
  }

  onInboundEvent(handler: (event: InboundChannelEvent) => Promise<void>): void {
    this.handlers.push(handler);
  }

  /**
   * Dispatches a raw `im.message.receive_v1` event payload through the
   * adapter's deduplication, parsing, and per-chat sequential queue pipeline.
   */
  async receiveRawEvent(rawPayload: unknown): Promise<void> {
    if (this.monitorHandle) {
      await this.monitorHandle.dispatchRawEvent(rawPayload);
      return;
    }
    const dedupeKey = resolveFeishuMessageDedupeKey(rawPayload);
    if (dedupeKey && this.dedupe.peek(dedupeKey)) {
      return;
    }

    const queueKey = extractRawQueueKey(rawPayload);
    await this.queue.enqueue(queueKey, async () => {
      if (dedupeKey && this.dedupe.peek(dedupeKey)) {
        return;
      }
      const { chatType, messageType } = extractRawMessageMeta(rawPayload);
      const isGroupChat =
        chatType !== undefined &&
        chatType !== "p2p" &&
        chatType !== "private" &&
        chatType !== "dm";
      if (!this.botOpenId && isGroupChat) {
        await this.ensureBotOpenId();
      }
      const parsed = parseFeishuInboundEvent(rawPayload, {
        botOpenId: this.botOpenId,
      });
      if (!parsed) {
        return;
      }
      if (hasUnresolvedGroupMention(rawPayload, this.botOpenId)) {
        if (dedupeKey) {
          this.dedupe.delete(dedupeKey);
        }
        throw new Error(
          "Feishu bot identity is not resolved; a group message with structured mentions cannot be classified yet",
        );
      }
      if (parsed.chatType === "group" && !parsed.isGroupTrigger) {
        const followupAllowed = await this.resolveGroupFollowupTopic(parsed);
        if (!followupAllowed) {
          return;
        }
      }
      if (
        messageType === "merge_forward" &&
        this.clientInstance &&
        parsed.text === "[Merged and Forwarded Message]"
      ) {
        const fetched = await getMessageFeishu(this.clientInstance, {
          messageId: parsed.messageId,
        });
        if (fetched?.content) {
          parsed.text = fetched.content;
        }
      }

      try {
        for (const handler of this.handlers) {
          await handler(parsed);
        }
        if (dedupeKey) {
          this.dedupe.record(dedupeKey);
        }
      } catch (err) {
        if (dedupeKey) {
          this.dedupe.delete(dedupeKey);
        }
        this.logger.error("Feishu inbound handler error", {
          messageId: parsed.messageId,
          threadScopeKey: parsed.threadScopeKey,
          error: err,
        });
        throw err;
      }
    });
  }

  /**
   * Dispatches a raw `application.bot.menu_v6` event payload through the
   * adapter's deduplication, parsing, and per-user DM sequential queue pipeline.
   */
  async receiveRawBotMenuEvent(rawPayload: unknown): Promise<void> {
    if (this.monitorHandle) {
      await this.monitorHandle.dispatchRawBotMenuEvent(rawPayload);
      return;
    }
    const parsed = parseFeishuBotMenuEvent(rawPayload);
    if (!parsed) {
      this.logger.debug("Ignoring unrecognized or incomplete Feishu bot menu event");
      return;
    }
    const dedupeKey = `feishu:default:${parsed.messageId}`;
    if (this.dedupe.peek(dedupeKey)) {
      return;
    }
    await this.queue.enqueue(parsed.threadScopeKey, async () => {
      if (this.dedupe.peek(dedupeKey)) {
        return;
      }
      try {
        for (const handler of this.handlers) {
          await handler(parsed);
        }
        this.dedupe.record(dedupeKey);
      } catch (err) {
        this.dedupe.delete(dedupeKey);
        this.logger.error("Feishu bot menu handler error", {
          messageId: parsed.messageId,
          threadScopeKey: parsed.threadScopeKey,
          error: err,
        });
        throw err;
      }
    });
  }

  splitTextChunks(text: string): string[] {
    if (!text) {
      return [];
    }
    return chunkFeishuOutboundText(text);
  }

  splitPlainTextChunks(text: string): string[] {
    if (!text) {
      return [];
    }
    return chunkFeishuPostMarkdown(text);
  }

  splitTextMessageChunks(text: string): string[] {
    if (!text) {
      return [];
    }
    return chunkFeishuTextMessage(text);
  }

  /**
   * Starts best-effort processing reaction feedback (`Typing`, falling back to `OnIt`
   * if unavailable) on the inbound Feishu message without blocking reply dispatch.
   * Reaction state lives only in gateway process memory (reactions left behind before
   * a gateway restart are not cleaned up).
   */
  beginProcessingFeedback(
    context: ProcessingFeedbackContext,
  ): ProcessingFeedbackHandle | null {
    const messageId = context.event.messageId.trim();
    if (!messageId || messageId.startsWith("menu:")) {
      return null;
    }

    let client: Lark.Client;
    try {
      client = this.getClient();
    } catch {
      return null;
    }

    let reactionId: string | null = null;
    let withdrawn = false;
    let settled = false;
    let settlePromise: Promise<void> | null = null;

    const addTask = (async () => {
      const emojiType = this.processingEmojiType;
      const first = await addFeishuReaction(client, {
        messageId,
        emojiType,
      });
      if (first.withdrawn) {
        withdrawn = true;
        this.logger.debug(
          "Feishu original message withdrawn before processing reaction",
          { messageId },
        );
        return;
      }
      if (first.ok) {
        reactionId = first.reactionId;
        return;
      }
      // Fallback per message (no shared mutable flag) so concurrent messages
      // hitting an unavailable primary emoji each fall back independently.
      if (
        first.invalidEmojiType &&
        this.processingEmojiFallbackType &&
        this.processingEmojiFallbackType !== emojiType
      ) {
        const fallback = await addFeishuReaction(client, {
          messageId,
          emojiType: this.processingEmojiFallbackType,
        });
        if (fallback.withdrawn) {
          withdrawn = true;
          this.logger.debug(
            "Feishu original message withdrawn during fallback processing reaction",
            { messageId },
          );
          return;
        }
        if (fallback.ok) {
          reactionId = fallback.reactionId;
          return;
        }
        this.logger.warn("Feishu fallback processing reaction failed", {
          messageId,
          emojiType: this.processingEmojiFallbackType,
          error: fallback.error,
        });
        return;
      }
      this.logger.debug("Feishu processing reaction skipped", {
        messageId,
        emojiType,
        error: first.error,
      });
    })().catch((err) => {
      this.logger.warn("Feishu processing reaction unexpected error", {
        messageId,
        error: err,
      });
    });

    return {
      settle: (outcome: ProcessingFeedbackOutcome): Promise<void> => {
        if (settled) {
          return settlePromise ?? Promise.resolve();
        }
        settled = true;
        settlePromise = (async () => {
          await addTask;
          if (withdrawn) {
            return;
          }
          if (reactionId) {
            const removed = await removeFeishuReaction(client, {
              messageId,
              reactionId,
            });
            if (removed.withdrawn) {
              withdrawn = true;
              this.logger.debug(
                "Feishu original message withdrawn before removing processing reaction",
                { messageId, reactionId },
              );
              return;
            }
            if (!removed.ok) {
              this.logger.warn("Feishu processing reaction removal failed", {
                messageId,
                reactionId,
                error: removed.error,
              });
            }
          }
          if (
            outcome === "delivery_failed" &&
            !withdrawn &&
            this.failedEmojiType
          ) {
            const addedFailure = await addFeishuReaction(client, {
              messageId,
              emojiType: this.failedEmojiType,
            });
            if (addedFailure.withdrawn) {
              withdrawn = true;
              this.logger.debug(
                "Feishu original message withdrawn before adding failure reaction",
                { messageId },
              );
              return;
            }
            if (!addedFailure.ok) {
              this.logger.warn("Feishu failure reaction add failed", {
                messageId,
                emojiType: this.failedEmojiType,
                error: addedFailure.error,
              });
            }
          }
        })().catch((err) => {
          this.logger.warn("Feishu processing feedback settle error", {
            messageId,
            outcome,
            error: err,
          });
        });
        return settlePromise;
      },
    };
  }

  async sendTextChunk(
    options: SendTextChunkOptions,
  ): Promise<SendTextChunkResult> {
    const client = this.getClient();
    const target = resolveDaltonOutboundTarget({
      targetAddress: options.targetAddress,
      recipientPlatformUserId: options.recipientPlatformUserId,
    });
    if (!target) {
      throw new ChannelDeliveryError(
        `Unable to resolve Feishu target for address "${options.targetAddress}"`,
        {
          outcome: "failed",
          code: "target_not_found",
        },
      );
    }

    const res = shouldUseFeishuCard(options.text)
      ? await sendStructuredCardFeishu(client, {
          to: target,
          text: options.text,
          replyToMessageId: options.replyToMessageId,
          fallbackReplyToMessageIds: options.fallbackReplyToMessageIds,
          replyInThread: options.replyInThread,
          allowDirectFallback: options.allowDirectFallback,
          webBaseUrl: options.webBaseUrl,
          threadId: options.threadId,
          logger: this.logger,
        })
      : await sendMessageFeishu(client, {
          to: target,
          text: options.text,
          replyToMessageId: options.replyToMessageId,
          fallbackReplyToMessageIds: options.fallbackReplyToMessageIds,
          replyInThread: options.replyInThread,
          allowDirectFallback: options.allowDirectFallback,
        });

    let externalTopicId: string | null =
      res.threadId ?? options.externalTopicId ?? null;
    if (
      options.replyInThread &&
      res.repliedInThread &&
      !externalTopicId &&
      res.messageId
    ) {
      try {
        const fetched = await getMessageFeishu(client, {
          messageId: res.messageId,
        });
        if (fetched?.threadId) {
          externalTopicId = fetched.threadId;
        }
      } catch (err) {
        this.logger.warn("Feishu getMessageFeishu failed while resolving topic id", {
          messageId: res.messageId,
          error: err,
        });
      }
    }
    return {
      messageId: res.messageId,
      resolvedAddress: options.targetAddress,
      ...(externalTopicId ? { externalTopicId } : {}),
      ...(typeof res.repliedInThread === "boolean"
        ? { repliedInThread: res.repliedInThread }
        : {}),
      ...(typeof res.usedDirectFallback === "boolean"
        ? { usedDirectFallback: res.usedDirectFallback }
        : {}),
    };
  }

  async sendPlainText(options: {
    targetAddress: string;
    text: string;
    recipientPlatformUserId?: string | null;
  }): Promise<{ messageId: string }> {
    const client = this.getClient();
    const target = resolveDaltonOutboundTarget({
      targetAddress: options.targetAddress,
      recipientPlatformUserId: options.recipientPlatformUserId,
    });
    if (!target) {
      throw new ChannelDeliveryError(
        `Unable to resolve Feishu target for address "${options.targetAddress}"`,
        {
          outcome: "failed",
          code: "target_not_found",
        },
      );
    }
    const res = await sendMessageFeishu(client, {
      to: target,
      text: options.text,
    });
    return { messageId: res.messageId };
  }

  async sendTextMessage(options: {
    targetAddress: string;
    text: string;
    recipientPlatformUserId?: string | null;
  }): Promise<{ messageId: string }> {
    const client = this.getClient();
    const target = resolveDaltonOutboundTarget({
      targetAddress: options.targetAddress,
      recipientPlatformUserId: options.recipientPlatformUserId,
    });
    if (!target) {
      throw new ChannelDeliveryError(
        `Unable to resolve Feishu target for address "${options.targetAddress}"`,
        {
          outcome: "failed",
          code: "target_not_found",
        },
      );
    }
    const res = await sendTextMessageFeishu(client, {
      to: target,
      text: options.text,
    });
    return { messageId: res.messageId };
  }

  async sendFile(options: SendFileOptions): Promise<SendFileResult> {
    const client = this.getClient();
    const target = resolveDaltonOutboundTarget({
      targetAddress: options.targetAddress,
      recipientPlatformUserId: options.recipientPlatformUserId,
    });
    if (!target) {
      throw new ChannelDeliveryError(
        `Unable to resolve Feishu target for address "${options.targetAddress}"`,
        {
          outcome: "failed",
          code: "target_not_found",
        },
      );
    }

    const res = await sendMediaFeishu(client, {
      to: target,
      buffer: options.content,
      filePath: options.filePath,
      fileName: options.filename,
      mimeType: options.mimeType,
      verifyRecipientBeforeSend: options.verifyRecipientBeforeSend,
    });

    return {
      messageId: res.messageId,
      status: "sent",
      reason: null,
    };
  }

  async sendCard(options: SendCardOptions): Promise<SendCardResult> {
    const client = this.getClient();
    const target = resolveDaltonOutboundTarget({
      targetAddress: options.targetAddress,
      recipientPlatformUserId: options.recipientPlatformUserId,
    });
    if (!target) {
      throw new ChannelDeliveryError(
        `Unable to resolve Feishu target for address "${options.targetAddress}"`,
        {
          outcome: "failed",
          code: "target_not_found",
        },
      );
    }

    const resolvedCard = structuredClone(options.card);
    const imagesByPlaceholder = new Map<string, SendCardImageInput>();
    for (const img of options.images ?? []) {
      const ph = img.placeholder.trim();
      if (!ph) {
        throw new ChannelDeliveryError(
          "Feishu card image input cannot have an empty placeholder",
          { outcome: "failed", code: "not_allowed" },
        );
      }
      imagesByPlaceholder.set(ph, img);
    }

    const foundPlaceholders: string[] = [];
    collectFeishuCardPlaceholderPaths(resolvedCard, foundPlaceholders);
    const uniquePlaceholders = new Set<string>();
    for (const ph of foundPlaceholders) {
      if (!ph || !imagesByPlaceholder.has(ph)) {
        throw new ChannelDeliveryError(
          `Unresolved __img__ placeholder in Feishu Card 2.0: "${ph}"`,
          { outcome: "failed", code: "not_allowed" },
        );
      }
      uniquePlaceholders.add(ph);
    }
    if (uniquePlaceholders.size !== imagesByPlaceholder.size) {
      throw new ChannelDeliveryError(
        "Feishu Card 2.0 image inputs contain unreferenced placeholders",
        { outcome: "failed", code: "not_allowed" },
      );
    }

    const uploadedKeys = new Map<string, string>();
    for (const ph of uniquePlaceholders) {
      const imgInput = imagesByPlaceholder.get(ph)!;
      const uploaded = await uploadImageFeishu(client, {
        image: imgInput.content,
        imageType: "message",
      });
      uploadedKeys.set(ph, uploaded.imageKey);
    }

    replaceFeishuCardPlaceholdersInPlace(resolvedCard, uploadedKeys);

    const remainingPlaceholders: string[] = [];
    collectFeishuCardPlaceholderPaths(resolvedCard, remainingPlaceholders);
    if (remainingPlaceholders.length > 0) {
      throw new ChannelDeliveryError(
        "Unresolved __img__ placeholder remained after image upload",
        { outcome: "failed", code: "not_allowed" },
      );
    }

    const { card: normalizedCard, normalizedPaths } =
      normalizeFeishuCard(resolvedCard);
    if (normalizedPaths.length > 0) {
      this.logger.info("feishu_card_normalized", {
        normalized_paths: normalizedPaths,
      });
    }

    try {
      assertFeishuCardWithinEnvelope(normalizedCard, "Feishu outbound card");
    } catch (err) {
      throw new ChannelDeliveryError(
        err instanceof Error ? err.message : String(err),
        { outcome: "failed", code: "not_allowed" },
      );
    }

    if (options.verifyRecipientBeforeSend) {
      await options.verifyRecipientBeforeSend();
    }

    const res = await sendCardFeishu(client, {
      to: target,
      card: normalizedCard,
      fallbackSourceCard: options.fallbackSourceCard ?? resolvedCard,
      replyToMessageId: options.replyToMessageId,
      replyInThread: options.replyInThread,
      webBaseUrl: options.webBaseUrl,
      threadId: options.threadId,
      workspaceId: options.workspaceId,
      logger: this.logger,
    });
    return {
      messageId: res.messageId,
      resolvedAddress: options.targetAddress,
      ...(res.usedMarkdownFallback
        ? {
            usedMarkdownFallback: true,
            markdownFallbackLinkCount: res.markdownFallbackLinkCount ?? 0,
          }
        : {}),
    };
  }

  onApprovalResumeClaimed(
    handler: (claim: ApprovalResumeClaimEvent) => Promise<void>,
  ): void {
    this.cardActionController.setOnResumeClaimed(handler);
  }

  private parseApprovalMintMeta(mintData?: Record<string, unknown>): {
    targetChannelId: string | null;
    clientMsgUuid?: string;
  } {
    const rawP2pChatId =
      typeof mintData?.p2p_chat_id === "string"
        ? mintData.p2p_chat_id.trim()
        : "";
    const rawClientMsgUuid =
      typeof mintData?.client_msg_uuid === "string"
        ? mintData.client_msg_uuid.trim()
        : "";
    return {
      targetChannelId: rawP2pChatId.startsWith("oc_") ? rawP2pChatId : null,
      ...(rawClientMsgUuid ? { clientMsgUuid: rawClientMsgUuid } : {}),
    };
  }

  buildApprovalReconcileMeta(params: {
    cardChatType: "dm" | "group";
    cardDeliveryAddress: string;
    mintData?: Record<string, unknown>;
  }): Record<string, unknown> {
    const { targetChannelId, clientMsgUuid } = this.parseApprovalMintMeta(
      params.mintData,
    );
    return {
      card_chat_type: params.cardChatType,
      card_delivery_address: params.cardDeliveryAddress,
      ...(targetChannelId ? { target_channel_id: targetChannelId } : {}),
      ...(clientMsgUuid ? { client_msg_uuid: clientMsgUuid } : {}),
    };
  }

  async sendApprovalCard(
    options: SendApprovalCardOptions,
  ): Promise<SendApprovalCardResult> {
    const client = this.getClient();
    const target = resolveDaltonOutboundTarget({
      targetAddress: options.targetAddress,
      recipientPlatformUserId: options.recipientPlatformUserId,
    });
    if (!target) {
      throw new ChannelDeliveryError(
        `Unable to resolve Feishu target for address "${options.targetAddress}"`,
        {
          outcome: "failed",
          code: "target_not_found",
        },
      );
    }

    // Reuse the single parse prepared in `buildApprovalReconcileMeta` when passed by orchestrator.
    let p2pChatId: string | null;
    let clientMsgUuid: string | undefined;
    if (options.reconcileMeta) {
      p2pChatId =
        typeof options.reconcileMeta.target_channel_id === "string"
          ? options.reconcileMeta.target_channel_id
          : null;
      clientMsgUuid =
        typeof options.reconcileMeta.client_msg_uuid === "string"
          ? options.reconcileMeta.client_msg_uuid
          : undefined;
    } else {
      const parsedMeta = this.parseApprovalMintMeta(options.mintData);
      p2pChatId = parsedMeta.targetChannelId;
      clientMsgUuid = parsedMeta.clientMsgUuid;
    }

    const card = buildFeishuApprovalCard({
      actionLabel: options.actionLabel,
      summary: options.summary,
      token: options.token,
      riskTier: options.riskTier,
      webUrl: options.webUrl,
      locale: options.locale,
    });

    const res = await sendCardFeishu(client, {
      to: target,
      card,
      replyToMessageId: options.replyToMessageId,
      replyInThread: options.replyInThread,
      uuid: clientMsgUuid,
      threadId: options.threadId,
      logger: this.logger,
    });

    if (res.messageId) {
      this.cardActionController.rememberCard(res.messageId, {
        actionLabel: options.actionLabel,
        summary: options.summary,
        webUrl: options.webUrl ?? null,
        locale: options.locale,
        threadId: options.threadId ?? null,
        runId: options.runId ?? null,
        interruptId: options.interruptId ?? null,
      });
    }

    // Bind only a real Feishu conversation chat_id (`oc_...`), NEVER a user open_id (`ou_...`).
    const receiptChatId = res.chatId?.trim() ?? "";
    const resolvedChannelId = receiptChatId.startsWith("oc_")
      ? receiptChatId
      : p2pChatId;

    return {
      messageId: res.messageId,
      channelId: resolvedChannelId,
      resolvedAddress: options.targetAddress,
    };
  }

  async patchApprovalCardTerminal(
    options: PatchApprovalCardTerminalOptions,
  ): Promise<PatchApprovalCardTerminalResult> {
    return await this.cardActionController.patchTerminalCard(options);
  }

  async downloadAttachment(
    descriptor: InboundAttachmentDescriptor,
    event: InboundChannelEvent,
  ): Promise<DownloadedAttachment> {
    const client = this.getClient();
    const rawMsg =
      event.rawPayload &&
      typeof event.rawPayload === "object" &&
      "message" in event.rawPayload &&
      event.rawPayload.message &&
      typeof event.rawPayload.message === "object"
        ? (event.rawPayload.message as {
            message_type?: string;
            msg_type?: string;
          })
        : undefined;
    const rawMsgType = (rawMsg?.message_type ?? rawMsg?.msg_type ?? "")
      .trim()
      .toLowerCase();
    const resourceType: "image" | "file" =
      rawMsgType === "file" ||
      rawMsgType === "audio" ||
      rawMsgType === "media" ||
      rawMsgType === "video" ||
      rawMsgType === "sticker"
        ? "file"
        : rawMsgType === "image" ||
            descriptor.mimeType.toLowerCase().startsWith("image/")
          ? "image"
          : "file";

    const downloaded = await downloadMessageResourceStreamFeishu(client, {
      messageId: event.messageId,
      fileKey: descriptor.id,
      type: resourceType,
      maxBytes: FEISHU_MAX_INBOUND_BYTES,
      originalFilename: descriptor.filename,
      originalMimeType: descriptor.mimeType,
    });
    return {
      content: downloaded.buffer ?? Buffer.alloc(0),
      ...(downloaded.stream ? { stream: downloaded.stream } : {}),
      ...(downloaded.sizeBytes !== undefined
        ? { sizeBytes: downloaded.sizeBytes }
        : {}),
      filename: downloaded.filename,
      mimeType: downloaded.mimeType,
    };
  }

  async listAvailableChats(_params: {
    userId: string;
    platformUserId: string;
  }): Promise<AvailableChatsResult> {
    const client = this.getClient();
    const listing = await listFeishuDirectoryGroupsDetailed(client);
    return {
      chats: listing.groups.map((group) => ({
        address: `feishu:${group.id}`,
        name: group.name || group.id,
        kind: "group" as const,
      })),
      complete: listing.complete,
      error: listing.error,
    };
  }

  async checkTargetLive(params: {
    userId: string;
    platformUserId?: string | null;
    address: string;
    purpose: string;
  }): Promise<CheckTargetLiveResult> {
    const normalized = normalizeFeishuTarget(params.address);
    if (!normalized) {
      return {
        ok: false,
        address: null,
        message: "Target address cannot be empty.",
      };
    }

    if (normalized === "@me") {
      return {
        ok: true,
        address: "feishu:@me",
        name: "Direct Message",
        message: null,
      };
    }

    const chatId = stripFeishuProviderPrefix(normalized);
    if (!chatId.startsWith("oc_")) {
      return {
        ok: false,
        address: null,
        message: `Unsupported Feishu target address "${params.address}". Expected "feishu:@me" or "feishu:oc_...".`,
      };
    }

    const client = this.getClient();
    const senderOpenId = params.platformUserId?.trim();
    if (params.purpose === "data_task_notification" || !senderOpenId) {
      try {
        const listing = await listFeishuDirectoryGroupsDetailed(client, {
          limit: MAX_FEISHU_DIRECTORY_PAGES * 100,
          pageSize: 100,
          maxPages: MAX_FEISHU_DIRECTORY_PAGES,
        });
        if (!listing.complete || listing.error !== null) {
          return {
            ok: false,
            address: null,
            code: "unavailable",
            message:
              listing.error ??
              "Feishu bot group enumeration was incomplete; refusing unconfirmed group access.",
          };
        }
        const matchedGroup = listing.groups.find(
          (group) => group.id === chatId,
        );
        if (!matchedGroup) {
          return {
            ok: false,
            address: null,
            code: "not_allowed",
            message: `Dedicated Feishu bot is not a member of group ${chatId}.`,
          };
        }
        const chatInfo = await getChatInfo(client, chatId);
        return {
          ok: true,
          address: `feishu:${chatId}`,
          name: chatInfo.name || matchedGroup.name || chatId,
          message: null,
        };
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        const isNotAllowed =
          /permission denied|not a member|not exist|not found|no permission/i.test(
            msg,
          );
        return {
          ok: false,
          address: null,
          code: isNotAllowed ? "not_allowed" : "unavailable",
          message: msg,
        };
      }
    }

    try {
      const chatInfo = await getChatInfo(client, chatId);
      await assertFeishuChatMember(client, chatId, senderOpenId);
      return {
        ok: true,
        address: `feishu:${chatId}`,
        name: chatInfo.name || chatId,
        message: null,
      };
    } catch (err) {
      return {
        ok: false,
        address: null,
        message: err instanceof Error ? err.message : String(err),
      };
    }
  }
}
