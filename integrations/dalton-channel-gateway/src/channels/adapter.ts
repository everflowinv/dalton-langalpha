import type {
  BackendClient,
  WeixinPreflightAuthorizedData,
  WeixinPreflightSendResponse,
} from "../backend-client.js";
import type { GatewayLeaseManager } from "../gateway-lease.js";
import {
  degradeOversizedLink,
  findAtomicLinkSpans,
  findSpanStraddling,
} from "../shared/text.js";
import type {
  AvailableChatItem,
  ChannelPlatform,
  InboundAttachmentDescriptor,
  InboundChannelEvent,
  NativeInteractionEvent,
  OneTimeWeixinReplyEnvelope,
} from "../types.js";

export type ChannelErrorOutcome =
  | "failed"
  | "unknown"
  | "rate_limited";
export type ChannelErrorCode =
  | "target_not_found"
  | "rate_limited"
  | "unavailable"
  | "not_allowed";

export class ChannelDeliveryError extends Error {
  readonly outcome: ChannelErrorOutcome;
  readonly code: ChannelErrorCode;
  readonly retryAfterMs?: number;
  readonly retryable?: boolean;
  readonly denyCode?: string;
  readonly errorDetail?: string;
  readonly platformErrorCode?: number | string;

  constructor(
    message: string,
    options: {
      outcome: ChannelErrorOutcome;
      code: ChannelErrorCode;
      retryAfterMs?: number;
      retryable?: boolean;
      denyCode?: string;
      errorDetail?: string;
      platformErrorCode?: number | string;
    },
  ) {
    super(message);
    this.name = "ChannelDeliveryError";
    this.outcome = options.outcome;
    this.code = options.code;
    this.retryAfterMs = options.retryAfterMs;
    this.retryable = options.retryable;
    this.denyCode = options.denyCode;
    this.errorDetail = options.errorDetail;
    this.platformErrorCode = options.platformErrorCode;
  }
}

export interface SendTextChunkOptions {
  targetAddress: string;
  recipientPlatformUserId?: string | null;
  text: string;
  chunkIndex: number;
  totalChunks: number;
  replyToMessageId?: string | null;
  /** Feishu: reply in topic (`reply_in_thread: true`) for bot-owned group topics. */
  replyInThread?: boolean;
  /** Feishu: backup anchor message IDs inside the same topic if primary reply target was withdrawn. */
  fallbackReplyToMessageIds?: string[];
  /** Feishu: allow falling back to main-group direct message when reply target is withdrawn (default true; false for established topics). */
  allowDirectFallback?: boolean;
  /** Existing platform topic/thread ID (`omt_xxx` on Feishu, thread channel ID on Discord). */
  externalTopicId?: string | null;
  /** Optional public web base URL & thread ID for fallback notices when original message was deleted. */
  webBaseUrl?: string | null;
  threadId?: string | null;
  newThread?: boolean;
  threadScopeKey?: string | null;
  /**
   * Stable delivery id from DeliveryService. Discord standalone thread recovery
   * is bound to this id, the parent channel, and the current bot.
   */
  deliveryKey?: string | null;
  /**
   * Thread address already stored for this delivery. When set, Discord posts
   * into that thread and does not create another one.
   */
  confirmedThreadAddress?: string | null;
  /**
   * Called after Discord confirms a new thread and before the message POST.
   * The send does not continue unless this resolves.
   */
  onConfirmedThread?: (confirmed: { address: string }) => Promise<void>;
  weixinContextToken?: string | null;
  inboundMessageId?: string | null;
  /** Claim attempt generation from I-6 (used by Weixin `preflight-send`). */
  deliveryAttempt?: number;
  /** Authoritative Weixin preflight credentials for this exact chunk send. */
  weixinPreflight?: WeixinPreflightAuthorizedData | null;
  weixinAccountId?: string | null;
  /** Optional abort signal created before preflight to cancel on lease loss or account change. */
  signal?: AbortSignal;
  /** Optional Discord message components (e.g. ActionRow with Link Button). */
  components?: Array<Record<string, unknown>>;
}

export interface SendTextChunkResult {
  messageId: string;
  resolvedAddress?: string;
  /** Platform topic/thread ID discovered or created when sending this chunk (e.g. Feishu `omt_xxx`, Discord thread channel ID). */
  externalTopicId?: string | null;
  /** Feishu: true when the chunk was confirmed sent via `im.message.reply` with `reply_in_thread: true`. */
  repliedInThread?: boolean;
  /** Feishu: true when topic/reply creation explicitly fell back to main-chat `im.message.create`. */
  usedDirectFallback?: boolean;
  /** Discord: true when starter message was deleted (10008) and the single parent-channel web notice completes the delivery. */
  terminalFallbackNotice?: boolean;
}

export interface SendFileOptions {
  targetAddress: string;
  recipientPlatformUserId?: string | null;
  path: string;
  filename: string;
  content: Buffer;
  filePath?: string;
  mimeType: string;
  threadScopeKey?: string | null;
  deliveryKey?: string | null;
  deliveryAttempt?: number;
  /**
   * Called immediately before dispatching the platform file message (for Feishu:
   * after media upload and before `im.message.create`/`reply`) to re-verify that
   * the pinned DM recipient binding is still active.
   */
  verifyRecipientBeforeSend?: () => Promise<void>;
  weixinContextToken?: string | null;
  inboundMessageId?: string | null;
  /** Authoritative Weixin preflight credentials before CDN upload. */
  weixinPreflight?: WeixinPreflightAuthorizedData | null;
  /** Called right after CDN upload and immediately before `sendmessage` to re-verify account authorization. */
  refreshWeixinPreflight?: () => Promise<WeixinPreflightSendResponse>;
  weixinAccountId?: string | null;
  /** Optional abort signal created before preflight to cancel on lease loss or account change. */
  signal?: AbortSignal;
  /** Optional Discord message components (e.g. ActionRow with Link Button). */
  components?: Array<Record<string, unknown>>;
}

export interface SendFileResult {
  messageId: string;
  status: "sent" | "linked";
  reason?: string | null;
}

/** One platform message that carries both text and a file. Used only for `text_and_file`. */
export interface SendTextWithFileOptions extends SendFileOptions {
  text: string;
  chunkIndex: number;
  totalChunks: number;
}

export interface SendCardImageInput {
  placeholder: string;
  content: Buffer;
  mimeType: string;
  filename: string;
}

export interface SendCardOptions {
  targetAddress: string;
  recipientPlatformUserId?: string | null;
  card: Record<string, unknown>;
  images?: SendCardImageInput[];
  replyToMessageId?: string | null;
  /** Feishu: reply in topic (`reply_in_thread: true`) for bot-owned group topics. */
  replyInThread?: boolean;
  /** Optional public web base URL & thread/workspace context for sandbox link rewriting in fallback markdown. */
  webBaseUrl?: string | null;
  threadId?: string | null;
  workspaceId?: string | null;
  /** Optional pre-normalization card source for 200621 markdown fallback so plain_text elements stay escaped. */
  fallbackSourceCard?: Record<string, unknown>;
  /** Optional DM recipient re-verification called after image upload and before card dispatch. */
  verifyRecipientBeforeSend?: () => Promise<void>;
}

export interface SendCardResult {
  messageId: string;
  resolvedAddress?: string;
  /** True when the card fell back to a minimal markdown-only card (e.g. Feishu 200621), stripping images and buttons. */
  usedMarkdownFallback?: boolean;
  /** Number of verified public links actually retained in the final markdown fallback body. */
  markdownFallbackLinkCount?: number;
}

export type ApprovalCardLocale = "zh" | "en";

export type ApprovalTerminalStatus =
  | "approved"
  | "rejected"
  | "expired"
  | "settled_other"
  | "failed";

/** Channel-agnostic interactive approval card request carrying only an opaque action token. */
export interface SendApprovalCardOptions {
  targetAddress: string;
  recipientPlatformUserId?: string | null;
  actionLabel: string;
  summary?: string;
  /** Opaque approval nonce minted by the backend (never includes business parameters). */
  token: string;
  riskTier: "L1" | "L2";
  webUrl?: string | null;
  replyToMessageId?: string | null;
  replyInThread?: boolean;
  threadId?: string | null;
  runId?: string | null;
  interruptId?: string | null;
  locale?: ApprovalCardLocale;
  /** Opaque channel-specific metadata returned by backend `mint` (interpreted only inside channel adapters). */
  mintData?: Record<string, unknown>;
  /** Adapter-prepared reconcile metadata from `buildApprovalReconcileMeta` so `sendApprovalCard` reuses the single parse. */
  reconcileMeta?: Record<string, unknown>;
}

export interface SendApprovalCardResult {
  messageId: string;
  channelId?: string | null;
  resolvedAddress?: string;
}

export interface PatchApprovalCardTerminalOptions {
  messageId: string;
  channelId?: string | null;
  actionLabel?: string;
  summary?: string;
  status: ApprovalTerminalStatus;
  actorName?: string | null;
  settledVia?: string | null;
  webUrl?: string | null;
  locale?: ApprovalCardLocale;
}

export interface PatchApprovalCardTerminalResult {
  patchStatus: "patched" | "deleted" | "uneditable_expired" | "retry";
  error?: string;
}

/** Generic claimed approval resume event emitted by interactive channel adapters to core orchestrator. */
export interface ApprovalResumeClaimEvent {
  platform: ChannelPlatform;
  decision: "approve" | "reject";
  actorPlatformUserId: string;
  actorName?: string;
  cardMessageId: string;
  cardChannelId?: string;
  claimId: string;
  requestKey: string;
  threadId: string;
  runId: string;
  interruptId: string;
  tokenHash: string;
  resumePayload: Record<string, unknown>;
  cardTargets?: Array<Record<string, unknown>>;
}

/**
 * Single authoritative parser for backend-claimed decisions in `resume_payload.hitl_response`.
 * Returns `"approve"` or `"reject"` only when explicitly present in the backend payload;
 * returns `null` otherwise (callers MUST NOT fall back to the raw button click decision).
 */
export function extractClaimedApprovalDecision(
  resumePayload: Record<string, unknown> | null | undefined,
): "approve" | "reject" | null {
  if (
    !resumePayload ||
    typeof resumePayload !== "object" ||
    Array.isArray(resumePayload)
  ) {
    return null;
  }
  const hitl = resumePayload.hitl_response;
  if (!hitl || typeof hitl !== "object" || Array.isArray(hitl)) {
    return null;
  }
  for (const entry of Object.values(hitl as Record<string, unknown>)) {
    if (
      !entry ||
      typeof entry !== "object" ||
      Array.isArray(entry) ||
      !Array.isArray((entry as Record<string, unknown>).decisions)
    ) {
      continue;
    }
    const first = (entry as { decisions: unknown[] }).decisions[0];
    if (
      first &&
      typeof first === "object" &&
      !Array.isArray(first) &&
      typeof (first as Record<string, unknown>).type === "string"
    ) {
      const lower = ((first as Record<string, unknown>).type as string)
        .trim()
        .toLowerCase();
      if (lower === "approve") return "approve";
      if (lower === "reject") return "reject";
    }
  }
  return null;
}

export interface DownloadedAttachment {
  content: Buffer;
  stream?: ReadableStream<Uint8Array>;
  sizeBytes?: number;
  filename: string;
  mimeType: string;
}

export interface AvailableChatsResult {
  chats: AvailableChatItem[];
  complete: boolean;
  error: string | null;
}

export interface ListAvailableChatsOptions {
  userId: string;
  platformUserId: string;
  /** Omitted tier fails closed: guild and channel names are not returned. */
  userTier?: string | null;
  /** Addresses the caller may see. Admins ignore this set. */
  viewableAddresses?: ReadonlySet<string> | readonly string[] | null;
}

/**
 * Membership for either a set or a readonly list. `instanceof Set` does not
 * exclude `ReadonlySet`, so the check walks the values instead of calling
 * `includes` on the union.
 */
function viewableListHas(viewable: Iterable<string>, address: string): boolean {
  for (const item of viewable) {
    if (item === address) return true;
  }
  return false;
}

/**
 * Mirrors `_user_can_manage_or_view_group_chat`: admins see every address,
 * external callers see none, and other callers see only an address in the
 * viewable set. A missing tier or set hides the address.
 */
export function canViewPlatformChat(options: {
  userTier?: string | null;
  address: string;
  viewableAddresses?: ReadonlySet<string> | readonly string[] | null;
}): boolean {
  if (options.userTier === "admin") return true;
  if (options.userTier !== "internal") return false;
  const viewable = options.viewableAddresses;
  if (!viewable) return false;
  return viewableListHas(viewable, options.address);
}

export interface CheckTargetLiveResult {
  ok: boolean;
  address: string | null;
  name?: string | null;
  code?: ChannelErrorCode | null;
  message: string | null;
}

export interface WeixinQrStartResult {
  qrcode_url?: string;
  qrcode_img_content?: string;
  session_key: string;
  status?: string;
  expires_at?: string;
  message?: string;
  login_version?: number;
}

export interface WeixinQrWaitResult {
  session_key?: string;
  status:
    | "wait"
    | "scaned"
    | "confirmed"
    | "expired"
    | "verify_code"
    | "need_verify"
    | "need_verifycode"
    | "superseded"
    | "error";
  connected?: boolean;
  already_connected?: boolean;
  account_id?: string | null;
  account_status?: string | null;
  accounts_revision?: number | null;
  pending_verification?: boolean;
  revoked?: boolean;
  code?: string | null;
  ilink_bot_id?: string | null;
  ilink_user_id?: string | null;
  ilink_username?: string | null;
  bot_generation?: number | null;
  expires_at?: string | null;
  bot_token?: string | null;
  base_url?: string | null;
  message?: string | null;
}

/**
 * Terminal outcome passed to `ProcessingFeedbackHandle.settle()`:
 * - `"done"`: at least one reply was delivered, or the turn finished cleanly.
 * - `"interrupted"`: a HITL / confirmation prompt was delivered and the turn is paused.
 * - `"failed"`: the turn failed, and an error notice was delivered to the user.
 * - `"delivery_failed"`: total failure where neither reply nor error notice could be delivered.
 */
export type ProcessingFeedbackOutcome =
  | "done"
  | "interrupted"
  | "failed"
  | "delivery_failed";

export interface ProcessingFeedbackContext {
  event: InboundChannelEvent;
}

/**
 * In-memory handle representing one inbound message's processing status feedback
 * (reaction and/or typing indicator). State lives strictly in gateway process
 * memory; indicators left behind across a gateway restart are not cleaned up.
 */
export interface ProcessingFeedbackHandle {
  /**
   * Idempotently clear the in-progress indicator (and on `"delivery_failed"`,
   * add the platform's fallback failure reaction when supported).
   * Must be best-effort and never throw.
   */
  settle(outcome: ProcessingFeedbackOutcome): Promise<void> | void;
}

/**
 * Unified Channel Adapter contract for Phase 2 core & Phase 3 protocol implementations
 * (`feishu`, `discord`, `weixin` — §4.2 ~ §4.4).
 */
export interface ChannelAdapter {
  readonly platform: ChannelPlatform;

  /** Maximum characters per text message chunk on this platform. */
  readonly maxChunkChars: number;

  /** Whether credentials/config for this channel are present. */
  isConfigured(): boolean;

  /** Optional active platform App ID loaded by this adapter at startup (e.g., Feishu App ID). */
  getActiveAppId?(): string | undefined;

  /** Whether the channel runtime/connection is currently healthy. */
  isConnected(): boolean;

  /**
   * Optional outbound-send readiness check separating credential readiness
   * from an inbound WebSocket listener's health in outgoing-notification mode.
   */
  isReadyForOutbound?(): boolean;

  /** Start listening to the platform (no-op for unconfigured or test adapters). */
  start(): Promise<void>;

  /** Gracefully stop the platform listener. */
  stop(): Promise<void>;

  /** Register the gateway's inbound event handler. */
  onInboundEvent(handler: (event: InboundChannelEvent) => Promise<void>): void;

  /** Register the gateway's native interaction handler (e.g. Discord INTERACTION_CREATE). */
  onNativeInteraction?(handler: (event: NativeInteractionEvent) => Promise<void>): void;

  /** Split markdown/text into platform-sized chunks. */
  splitTextChunks(text: string): string[];

  /**
   * Split text for a Feishu post send. Adapters that omit this cannot
   * deliver ops-alert post text.
   */
  splitPlainTextChunks?(text: string): string[];

  /**
   * Split a literal platform text message. Feishu uses a character cap.
   * Adapters that omit this cannot deliver an automation-report `plain` item.
   */
  splitTextMessageChunks?(text: string): string[];

  /** Send a single text chunk to the platform. */
  sendTextChunk(options: SendTextChunkOptions): Promise<SendTextChunkResult>;

  /**
   * Send a Feishu post without the table/code-block card upgrade.
   * Ops alerts use this so a `|` in the fixed sentence stays a post.
   */
  sendPlainText?(options: {
    targetAddress: string;
    text: string;
    recipientPlatformUserId?: string | null;
  }): Promise<{ messageId: string }>;

  /**
   * Send `msg_type: "text"` with content `{"text": ...}`.
   * Automation report `plain` items use this and may pass a DM recipient.
   */
  sendTextMessage?(options: {
    targetAddress: string;
    text: string;
    recipientPlatformUserId?: string | null;
  }): Promise<{ messageId: string }>;

  /** Send a single file attachment to the platform. */
  sendFile(options: SendFileOptions): Promise<SendFileResult>;

  /**
   * Optional: one platform request that includes both `text` and the file.
   * Data-task `text_and_file` uses this when present. Adapters that omit it
   * keep the separate text-then-file sends.
   */
  sendTextWithFile?(options: SendTextWithFileOptions): Promise<SendFileResult>;

  /** Optional structured card send (e.g. Feishu Card Schema 2.0 with uploaded images). */
  sendCard?(options: SendCardOptions): Promise<SendCardResult>;

  /**
   * Optional interactive approval card send (channel-specific implementation lives inside
   * the channel adapter; core only supplies generic labels and the opaque token).
   */
  sendApprovalCard?(options: SendApprovalCardOptions): Promise<SendApprovalCardResult>;

  /**
   * Optional channel-specific reconciliation metadata builder for `bind-card(prepare_send)`.
   * Keeps platform-specific fields (e.g. Feishu `p2p_chat_id` / `client_msg_uuid`) inside
   * the channel module rather than core orchestrator.
   */
  buildApprovalReconcileMeta?(params: {
    cardChatType: "dm" | "group";
    cardDeliveryAddress: string;
    mintData?: Record<string, unknown>;
  }): Record<string, unknown>;

  /** Optional terminal update for an interactive approval card once the patch gate passes. */
  patchApprovalCardTerminal?(
    options: PatchApprovalCardTerminalOptions,
  ): Promise<PatchApprovalCardTerminalResult>;

  /** Register the core orchestrator's handler for claimed button-approval resumes. */
  onApprovalResumeClaimed?(
    handler: (claim: ApprovalResumeClaimEvent) => Promise<void>,
  ): void;

  /** Optional Discord message context-menu live REST permission verifier & message re-reader. */
  verifyAndFetchContextMenuSource?(params: {
    clickerPlatformUserId: string;
    sourceChatType: "dm" | "group";
    sourceGuildId?: string | null;
    sourceChannelId: string;
    targetMessageId: string;
    deliveryMode: "dm" | "public_thread";
    destChannelId?: string | null;
    lockedChatAddress?: string | null;
  }): Promise<
    | {
        readonly ok: true;
        readonly text: string;
        readonly attachments: InboundAttachmentDescriptor[];
        readonly authorName?: string;
      }
    | {
        readonly ok: false;
        readonly reason: string;
        readonly retryable: boolean;
      }
  >;

  /** Download an inbound attachment from the platform. */
  downloadAttachment(
    descriptor: InboundAttachmentDescriptor,
    event: InboundChannelEvent,
    options?: { signal?: AbortSignal },
  ): Promise<DownloadedAttachment>;

  /**
   * List chats/groups available to the user on this platform
   * (`GET /agent/settings/available`, `GET /agent/automation-targets`).
   */
  listAvailableChats(options: ListAvailableChatsOptions): Promise<AvailableChatsResult>;

  /**
   * Optional live platform verification of a target address
   * (e.g. verifying the bot is still a member of a group chat).
   */
  checkTargetLive?(options: {
    userId: string;
    platformUserId?: string | null;
    address: string;
    purpose: string;
  }): Promise<CheckTargetLiveResult>;

  /** Optional Weixin iLink multi-account & QR login methods (§3.1 ~ §3.5). */
  setBackendClient?(client: BackendClient): void;
  setLeaseManager?(lease: GatewayLeaseManager): void;
  /**
   * Record a newly confirmed bot-owned group topic in the adapter's in-memory
   * topic cache (and clear any negative cache entry for the same topic).
   */
  recordBotTopic?(info: {
    chatAddress: string;
    externalTopicId: string;
    canonicalScopeKey: string;
    initiatorPlatformUserId: string;
    rootMessageId?: string | null;
  }): void;
  /**
   * Loads and applies the initial managed account snapshot BEFORE the gateway lifts
   * startup write gating and before long-polling starts (R4 #5).
   */
  prepareStartupSnapshot?(): Promise<void>;
  /**
   * Synchronously abort every in-flight network request (sendmessage, CDN upload,
   * QR login, long-poll loops) without waiting for handlers to settle (D1 / §3.2).
   */
  abortAllInFlight?(): void;
  /**
   * Runs a Weixin preflight + send operation under a tracked AbortSignal registered BEFORE
   * `preflight-send` is called (Round 3 Decision #2), so lease loss or account invalidation
   * during preflight immediately aborts before `sendmessage` / CDN upload.
   */
  runWithAccountOperationSignal?<T>(
    accountId: string | null | undefined,
    fn: (ctx: {
      signal: AbortSignal;
      attachAccount: (id: string | null | undefined) => void;
    }) => Promise<T>,
  ): Promise<T>;
  /** Restart any pollable Weixin account monitors that exited transiently (e.g. brief lease dip). */
  ensurePollableMonitorsRunning?(): void;
  /**
   * Returns true iff the Weixin account referenced by `event` is still present,
   * pollable, and matches the exact `ilinkBotId` + `botGeneration` in the current snapshot.
   */
  isWeixinAccountGenerationActive?(
    event: Pick<
      InboundChannelEvent,
      "weixinAccountId" | "weixinBotId" | "weixinBotGeneration"
    >,
  ): boolean;
  onWeixinAccountInvalidated?(
    handler: (info: {
      accountId: string;
      reason: string;
      activeBotGeneration?: number;
      includeSameGeneration?: boolean;
    }) => void,
  ): void;
  hasAppliedStartupSnapshot?(): boolean;
  /**
   * Resolves to `true` once an authoritative startup/reconcile snapshot from the current
   * backend has been applied (or immediately when no backend is configured), or `false`
   * if aborted, stopped, or lease-expired before a snapshot is applied.
   */
  waitForStartupSnapshot?(signal?: AbortSignal): Promise<boolean>;
  triggerAccountsSync?(
    targetRevision?: number | null,
    reason?: string,
  ): Promise<{ ok: boolean; accepted_revision: number }>;
  /**
   * D16 one-time Weixin reply using inbound `context_token` directly without `preflight-send`.
   * Deduplicated by `dedupeKey` in process memory so retries do not duplicate the notice.
   */
  sendOneTimeReply?(
    envelope: OneTimeWeixinReplyEnvelope,
    dedupeKey?: string,
  ): Promise<{ sent: boolean; duplicate?: boolean; messageId?: string }>;
  startQrLogin?(options: {
    userId: string;
    sessionKey?: string;
    loginVersion?: number;
    expectedBotGeneration?: number;
    signal?: AbortSignal;
  }): Promise<WeixinQrStartResult>;
  waitQrLogin?(options: {
    userId: string;
    sessionKey: string;
    signal?: AbortSignal;
  }): Promise<WeixinQrWaitResult>;
  submitVerifyCode?(options: {
    userId: string;
    sessionKey: string;
    code: string;
    signal?: AbortSignal;
  }): Promise<WeixinQrWaitResult>;

  /**
   * Optional best-effort processing status feedback (reaction and/or typing indicator).
   * Implementations should fire platform status requests without blocking the main
   * reply flow; active handles live strictly in gateway process memory (indicators
   * left behind across a gateway restart are not cleaned up).
   */
  beginProcessingFeedback?(
    context: ProcessingFeedbackContext,
  ): ProcessingFeedbackHandle | null | Promise<ProcessingFeedbackHandle | null>;
}

/**
 * Default Markdown-aware chunk splitter respecting `maxChunkChars`, keeping
 * Markdown links intact across chunk boundaries and degrading oversized single
 * links to plain-text workspace hints.
 */
export function splitTextByLimit(text: string, maxChunkChars: number): string[] {
  if (!text) return [];
  if (text.length <= maxChunkChars) return [text];

  const chunks: string[] = [];
  let remaining = text;
  while (remaining.length > maxChunkChars) {
    const linkSpans = findAtomicLinkSpans(remaining);
    const minPreferred = Math.floor(maxChunkChars * 0.4);

    const findSafeDelimiter = (delim: string): number => {
      let idx = remaining.lastIndexOf(delim, maxChunkChars);
      while (idx > 0 && idx >= minPreferred) {
        if (!findSpanStraddling(linkSpans, idx)) {
          return idx;
        }
        idx = remaining.lastIndexOf(delim, idx - 1);
      }
      return -1;
    };

    let splitIdx = findSafeDelimiter("\n");
    if (splitIdx <= 0) {
      splitIdx = findSafeDelimiter(" ");
    }
    if (splitIdx <= 0) {
      splitIdx = maxChunkChars;
      // A hard cut must not split a surrogate pair (emoji etc.).
      const before = remaining.charCodeAt(splitIdx - 1);
      if (before >= 0xd800 && before <= 0xdbff && splitIdx > 1) {
        splitIdx -= 1;
      }
    }

    const straddling = findSpanStraddling(linkSpans, splitIdx);
    if (straddling) {
      if (straddling.start > 0) {
        splitIdx = straddling.start;
      } else {
        const degraded = degradeOversizedLink(straddling);
        if (degraded !== null && degraded.length < straddling.end) {
          remaining = degraded + remaining.slice(straddling.end);
          continue;
        }
      }
    }

    chunks.push(remaining.slice(0, splitIdx));
    remaining = remaining.slice(splitIdx).replace(/^\n/, "");
  }
  if (remaining.length > 0) {
    chunks.push(remaining);
  }
  return chunks;
}
