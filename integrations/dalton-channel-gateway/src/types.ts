import type { SessionCommandTargetKind } from "./commands.js";
import type { WeixinPersistedAttachmentMeta } from "./channels/weixin/types.js";

export type ChannelPlatform = "feishu" | "discord" | "weixin";

export const SUPPORTED_PLATFORMS: readonly ChannelPlatform[] = [
  "feishu",
  "discord",
  "weixin",
] as const;

export function isSupportedPlatform(value: string): value is ChannelPlatform {
  return (
    value === "feishu" ||
    value === "discord" ||
    value === "weixin"
  );
}

// ---------------------------------------------------------------------------
// §1.3.3 Internal Outcomes vs Public Statuses (strictly separated)
// ---------------------------------------------------------------------------

/**
 * Internal `conversation_turns.outcome` / `hook_outbox` values returned by `I-7 steers/reconcile` (§1.3.3).
 */
export const INTERNAL_OUTCOMES: ReadonlySet<string> = new Set([
  "success",
  "error",
  "interrupted",
  "cancelled",
  "stale_recovery",
  "delivered",
  "turn",
  "resumed",
  "returned",
  "dropped",
  "not_running",
]);

export const INTERNAL_REPLAY_NEEDED_OUTCOMES: ReadonlySet<string> = new Set([
  "success",
  "interrupted",
]);

/**
 * Public `status` values returned by `GET /api/v1/threads/{id}/status` and
 * `GET /api/v1/threads/dispatches/liveness` (§1.3.3 & `src/server/app/threads/messaging.py`).
 */
export const PUBLIC_LIVE_STATUSES: ReadonlySet<string> = new Set([
  "in_progress",
  "queued",
  "starting",
  "running",
  "streaming",
  "reconnecting",
  "recovering",
  "stopping",
  "compacting",
]);

export const PUBLIC_TERMINAL_STATUSES: ReadonlySet<string> = new Set([
  "idle",
  "completed",
  "interrupted",
  "error",
  "failed",
  "cancelled",
  "not_found",
]);

export const PUBLIC_REPLAY_NEEDED_STATUSES: ReadonlySet<string> = new Set([
  "completed",
  "interrupted",
]);

/**
 * Active wakeup states from `GET /api/v1/threads/{id}/wakeups` (`src/server/models/wakeup.py:29`).
 */
export const ACTIVE_WAKEUP_STATES: ReadonlySet<string> = new Set([
  "armed",
  "held",
  "held_usage",
]);

// ---------------------------------------------------------------------------
// Attachment & Text Limits (§1.2.1, §1.2.7, §1.3.1, `src/tools/messaging/tools.py:42`)
// ---------------------------------------------------------------------------

const ATTACHMENT_MIB = 1024 * 1024;

export interface ChannelAttachmentLimits {
  inboundFileBytes: number;
  inboundTotalBytes: number;
  outboundFileBytes: number;
  outboundImageBytes: number;
  outboundTotalBytes: number;
  inboundFileLabel: string;
  inboundTotalLabel: string;
}

export const CHANNEL_ATTACHMENT_LIMITS: Readonly<
  Record<ChannelPlatform, ChannelAttachmentLimits>
> = {
  feishu: {
    inboundFileBytes: 100 * ATTACHMENT_MIB,
    inboundTotalBytes: 200 * ATTACHMENT_MIB,
    outboundFileBytes: 30 * ATTACHMENT_MIB,
    outboundImageBytes: 10 * ATTACHMENT_MIB,
    outboundTotalBytes: 90 * ATTACHMENT_MIB,
    inboundFileLabel: "100 MB",
    inboundTotalLabel: "200 MB",
  },
  discord: {
    // Step 1 keeps 20 MiB / 50 MiB buffered inbound limits until Discord streaming lands in Step 2.
    inboundFileBytes: 20 * ATTACHMENT_MIB,
    inboundTotalBytes: 50 * ATTACHMENT_MIB,
    outboundFileBytes: 10 * ATTACHMENT_MIB,
    outboundImageBytes: 10 * ATTACHMENT_MIB,
    outboundTotalBytes: 30 * ATTACHMENT_MIB,
    inboundFileLabel: "20 MB",
    inboundTotalLabel: "50 MB",
  },
  weixin: {
    inboundFileBytes: 20 * ATTACHMENT_MIB,
    inboundTotalBytes: 50 * ATTACHMENT_MIB,
    outboundFileBytes: 20 * ATTACHMENT_MIB,
    outboundImageBytes: 10 * ATTACHMENT_MIB,
    outboundTotalBytes: 50 * ATTACHMENT_MIB,
    inboundFileLabel: "20 MB",
    inboundTotalLabel: "50 MB",
  },
};

export function getChannelAttachmentLimits(
  platform: ChannelPlatform,
): ChannelAttachmentLimits {
  return CHANNEL_ATTACHMENT_LIMITS[platform];
}

export function formatAttachmentSizeLimit(bytes: number): string {
  const mib = bytes / ATTACHMENT_MIB;
  if (Number.isInteger(mib) && mib >= 1) {
    return `${mib} MB`;
  }
  return `${Math.max(1, Math.round(mib * 10) / 10)} MB`;
}

export const MAX_ATTACHMENT_BYTES = 20 * ATTACHMENT_MIB; // 20 MB per-file default for inbound and unspecified channel
export const MAX_ATTACHMENT_COUNT = 10; // up to 10 files
export const MAX_TOTAL_ATTACHMENT_BYTES = 50 * ATTACHMENT_MIB; // 50 MB total default for inbound and unspecified channel
export const MAX_INLINE_IMAGE_BYTES = 5 * ATTACHMENT_MIB; // 5 MB inline image_url limit
export const MAX_SEND_TEXT_CHARS = 32_000;
export const MAX_AUTOMATION_FINAL_TEXT_CHARS = 20_000; // Matches `src/server/services/automation_delivery.py:74`

export const INLINE_IMAGE_MIME_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
]);

// ---------------------------------------------------------------------------
// Surface Rules (§1.3.1)
// ---------------------------------------------------------------------------

export function buildSurfaceRules(platform: ChannelPlatform): string {
  return [
    `<surface_rules platform="${platform}">`,
    `The user is chatting with you from ${platform}.`,
    `- Keep replies concise and easy to read on mobile.`,
    `- Write deliverables into the workspace using Write or Edit and reference them with workspace-relative Markdown links such as [Report](results/report.md).`,
    `- In direct messages, new or updated deliverables from this turn (reports, PDFs, spreadsheets, charts) are attached automatically after your reply; HTML pages and larger files are linked to the web workspace (sign-in required). In group chats, files are always linked to the web workspace instead of uploaded as attachments.`,
    `- Call \`send_message(text=..., files=[...])\` only when you need to send an extra message or push a file during the turn (for example, an existing file you did not write in this turn, or a message to another chat).`,
    `- Avoid wide Markdown tables (> 4 columns); use bullet lists or write a file instead.`,
    `</surface_rules>`,
  ].join("\n");
}

// ---------------------------------------------------------------------------
// HITL Pending Interrupt Shapes (§1.3.1, `src/server/services/runs/sse_producer.py:999`)
// ---------------------------------------------------------------------------

export type PendingInterruptKind =
  | "ask_user_question"
  | "web_only_approval"
  | "credit_pause";

export interface AskUserQuestionOption {
  id?: string;
  label: string;
}

export interface AskUserQuestionItem {
  id: string;
  question: string;
  allow_multiple?: boolean;
  options: AskUserQuestionOption[];
}

export interface InterruptActionRequest {
  type?: string;
  name?: string;
  tool?: string;
  action?: string;
  description?: string;
  prompt?: string;
  question?: string;
  options?: Array<string | AskUserQuestionOption>;
  allow_multiple?: boolean;
  message?: string;
  args?: Record<string, unknown>;
  questions?: unknown[];
  [key: string]: unknown;
}

export interface PendingInterruptState {
  interrupt_id: string;
  kind: PendingInterruptKind;
  category?: PendingInterruptKind;
  thread_id: string;
  run_id: string;
  turn_index?: number | null;
  action_type?: string;
  action_labels?: Record<string, string> | null;
  action_requests?: InterruptActionRequest[];
  questions?: AskUserQuestionItem[];
  prompt?: string;
}

// ---------------------------------------------------------------------------
// Inbound Message & Attachment Types (§1.3.1, §4.2 ~ §4.4)
// ---------------------------------------------------------------------------

export interface InboundAttachmentDescriptor {
  /** Platform-specific attachment key/URL/resource id. */
  id: string;
  filename: string;
  mimeType: string;
  sizeBytes?: number;
  /** Signed download URL when the platform provides one (Discord CDN). */
  url?: string;
  /** Fallback/proxy download URL when the platform provides one. */
  proxyUrl?: string;
  /** Platform channel id the attachment's message lives in, for re-fetching a fresh URL. */
  channelId?: string;
  /** Platform message id carrying this attachment, for re-fetching a fresh URL. */
  messageId?: string;
}

export interface UploadedAttachmentRecord {
  filename: string;
  workspace_path: string;
  mime_type: string;
  size_bytes: number;
  data_url?: string;
}

export interface InboundChannelEvent {
  platform: ChannelPlatform;
  platformUserId: string;
  platformUsername?: string;
  platformTenantKey?: string;
  /** `"dm"` for direct messages, `"group"` for group/channel chats. */
  chatType: "dm" | "group";
  /** Canonical address: `<platform>:@me` for DM or `<platform>:<chat_id>` for group. */
  chatAddress: string;
  /** Raw platform chat id (e.g. `oc_xxx`, `${guildId}/${channelId}`). */
  chatId: string;
  /** Optional display name of the group/channel. */
  chatName?: string;
  /**
   * Scope key isolating threads (`dm:${platform_user_id}`, `chat:${chat_id}`,
   * `chat:${chat_id}:topic:${root_id}`, `chat:${guild_id}/${channel_id}:thread:${thread_id}`).
   */
  threadScopeKey: string;
  /** Unique platform message ID (`message_id` / `msg.id`). */
  messageId: string;
  /** Platform topic/thread ID (`omt_xxx` for Feishu, thread channel ID for Discord) when inbound arrived inside a topic/thread. */
  externalTopicId?: string;
  /** Platform root message ID (`root_id` on Feishu, starter message ID on Discord) when inbound arrived inside a topic/thread. */
  rootMessageId?: string;
  /** User text content (trimmed or raw). */
  text: string;
  /** Unescaped raw text used for slash-command recognition and arguments when `text` is Markdown-rendered. */
  commandText?: string;
  /** Whether the message is a valid trigger in a group chat (explicit bot mention). */
  isGroupTrigger?: boolean;
  /** Inbound attachments on this message. */
  attachments?: InboundAttachmentDescriptor[];
  /** Weixin `account_id` (`dalton_weixin_accounts.id`) when `platform === "weixin"`. */
  weixinAccountId?: string;
  /** Weixin `context_token` when `platform === "weixin"`. */
  weixinContextToken?: string;
  /** Stable Weixin `ilink_bot_id` when `platform === "weixin"`. */
  weixinBotId?: string;
  /** Active Weixin `bot_generation` when `platform === "weixin"`. */
  weixinBotGeneration?: number;
  /** Protocol `seq` for Weixin context ordering. Platform time stays on `create_time_ms`. */
  weixinContextSeq?: number;
  /** Weixin media decryption metadata sent separately to backend so backend encrypts it at rest. */
  weixinMediaMeta?: WeixinPersistedAttachmentMeta[];
  /** Unsupported iLink item type codes (e.g. merged-forward) observed on this inbound message (contract §5.1 int[]). */
  unsupportedItemTypes?: number[];
  /** True when a Weixin voice message had no server-side text transcription. */
  voiceWithoutTranscription?: boolean;
  /** Arbitrary platform payload saved in `raw_payload`. */
  rawPayload?: Record<string, unknown>;
}

/**
 * D16 one-time Weixin reply returned by backend after conflict auto-unbind or `/unbind` (contract §0 / §5.1).
 * Dispatched directly with the inbound message's `context_token` without `preflight-send`.
 */
export interface OneTimeWeixinReplyEnvelope {
  bot_token: string;
  base_url: string;
  ilink_bot_id: string;
  recipient_id: string;
  context_token: string;
  text: string;
}

export type NativeInteractionAckOutcome = "acknowledged" | "failed" | "unknown";
export type NativeInteractionReplyOutcome = "sent" | "failed" | "expired" | "unknown";

export interface NativeAutocompleteChoice {
  name: string;
  value: string;
}

export interface NativeCommandResponder {
  readonly ackResult: {
    outcome: NativeInteractionAckOutcome;
    status?: number;
    discordCode?: number;
    retryAfterMs?: number;
    reason?: string;
  };
  readonly receivedAtMs: number;
  readonly expiresAtMs: number;
  isExpired(): boolean;
  sendPrivateReply(
    text: string,
    options?: {
      components?: Array<Record<string, unknown>>;
    },
  ): Promise<{
    outcome: NativeInteractionReplyOutcome;
    status?: number;
    discordCode?: number;
    retryAfterMs?: number;
    reason?: string;
  }>;
}

export interface NativeAutocompleteResponder {
  readonly receivedAtMs: number;
  respondChoices(choices: readonly NativeAutocompleteChoice[]): Promise<{
    outcome: NativeInteractionAckOutcome;
    status?: number;
    discordCode?: number;
    retryAfterMs?: number;
    reason?: string;
  }>;
}

export interface NativeCommandInteractionEvent {
  kind: "command";
  platform: "discord";
  interactionId: string;
  requestKey: string;
  applicationId: string;
  commandName: "main" | "workspace" | "new" | "stop";
  cmd: "workspace_list" | "workspace_switch" | "new" | "stop";
  targetKind?: SessionCommandTargetKind;
  workspaceId?: string;
  workspaceQuery?: string;
  platformUserId: string;
  platformUsername?: string;
  chatType: "dm" | "group";
  chatAddress: string;
  chatId: string;
  chatName?: string;
  threadScopeKey: string;
  rawPayload: Record<string, unknown>;
  responder: NativeCommandResponder;
}

export interface NativeAutocompleteInteractionEvent {
  kind: "autocomplete";
  platform: "discord";
  interactionId: string;
  applicationId: string;
  commandName: "workspace";
  focusedOptionName: "workspace";
  query: string;
  platformUserId: string;
  platformUsername?: string;
  chatType: "dm" | "group";
  chatAddress: string;
  chatId: string;
  chatName?: string;
  threadScopeKey: string;
  rawPayload: Record<string, unknown>;
  deadlineMs?: number;
  responder: NativeAutocompleteResponder;
}

export interface NativeComponentInteractionEvent {
  kind: "message_component";
  platform: "discord";
  interactionId: string;
  requestKey: string;
  applicationId: string;
  customId: string;
  componentType: number;
  values: string[];
  platformUserId: string;
  platformUsername?: string;
  chatType: "dm" | "group";
  chatAddress: string;
  chatId: string;
  chatName?: string;
  threadScopeKey: string;
  rawPayload: Record<string, unknown>;
  responder: NativeCommandResponder;
}

export interface NativeMessageContextCommandResponder {
  readonly receivedAtMs: number;
  readonly deadlineMs: number;
  respondModal(modal: {
    title: string;
    custom_id: string;
    components: Array<Record<string, unknown>>;
  }): Promise<{
    outcome: NativeInteractionAckOutcome;
    status?: number;
    discordCode?: number;
    retryAfterMs?: number;
    reason?: string;
  }>;
  respondEphemeralMessage(text: string): Promise<{
    outcome: NativeInteractionAckOutcome;
    status?: number;
    discordCode?: number;
    retryAfterMs?: number;
    reason?: string;
  }>;
}

export interface NativeMessageContextCommandInteractionEvent {
  kind: "message_context_command";
  platform: "discord";
  interactionId: string;
  applicationId: string;
  commandName: string;
  targetMessageId: string;
  platformUserId: string;
  platformUsername?: string;
  chatType: "dm" | "group";
  chatAddress: string;
  chatId: string;
  chatName?: string;
  guildId?: string;
  channelId: string;
  channelType?: number;
  parentId?: string;
  parentChannelType?: number;
  isThread: boolean;
  threadScopeKey: string;
  rawPayload: Record<string, unknown>;
  responder: NativeMessageContextCommandResponder;
}

export interface NativeModalSubmitInteractionEvent {
  kind: "modal_submit";
  platform: "discord";
  interactionId: string;
  requestKey: string;
  applicationId: string;
  customId: string;
  draftNonce: string;
  question: string;
  deliveryMode: "dm" | "public_thread";
  platformUserId: string;
  platformUsername?: string;
  chatType: "dm" | "group";
  chatAddress: string;
  chatId: string;
  chatName?: string;
  guildId?: string;
  channelId: string;
  parentId?: string;
  isThread: boolean;
  threadScopeKey: string;
  rawPayload: Record<string, unknown>;
  responder: NativeCommandResponder;
}

export type NativeInteractionEvent =
  | NativeCommandInteractionEvent
  | NativeAutocompleteInteractionEvent
  | NativeComponentInteractionEvent
  | NativeMessageContextCommandInteractionEvent
  | NativeModalSubmitInteractionEvent;

// ---------------------------------------------------------------------------
// `/agent/*` Request & Response Shapes (§1.2.1 ~ §1.2.7)
// ---------------------------------------------------------------------------

export interface AgentSendFileRef {
  path: string;
  workspace_id: string | null;
}

export interface AgentSendRequest {
  thread_id: string;
  run_id: string;
  tool_call_id?: string | null;
  turn_platform?: string | null;
  workspace_id?: string | null;
  target?: string | null;
  text: string;
  files?: AgentSendFileRef[];
  reply?: boolean;
  new_thread?: boolean;
  automation_execution_id?: string | null;
  idempotency_key?: string | null;
  retry_dedup_by_target?: boolean;
  payload_digest?: string | null;
  source_message_id?: string | null;
  captured_images?: Record<string, string> | null;
  channel_fallback_notice?: string | null;
  channel_fallback_notice_key?: string | null;
}

export interface TurnDeliverableItem {
  workspace_id: string;
  path: string;
  filename?: string;
  size: number;
  sha256: string;
  stamp?: {
    size: number;
    mtime: string;
    ctime: string;
    inode: string;
  };
  stamp_settled?: boolean;
  operation?: "write" | "edit" | string;
}

export interface AgentSendFileOutcome {
  path: string;
  workspace_id?: string | null;
  status: "sent" | "linked" | "failed" | "unknown" | "pending";
  reason: string | null;
}

export interface AgentSendResponse {
  status: "sent" | "partial" | "failed" | "unknown";
  code:
    | "not_linked"
    | "not_allowed"
    | "personal_integration_private_only"
    | "no_current_conversation"
    | "target_not_found"
    | "rate_limited"
    | "unavailable"
    | "in_flight"
    | null;
  address: string | null;
  current: boolean;
  duplicate: boolean;
  message: string;
  files: AgentSendFileOutcome[];
  error_detail?: string | null;
  channel_fallback_notice_delivered?: boolean;
}

export interface AgentTargetItem {
  address: string;
  kind: "dm" | "channel" | "group";
  name: string;
  preferred: boolean;
  thread?: { last_used_at: number } | null;
}

export interface AgentTargetUnavailable {
  platform: string;
  reason: string;
  message: string;
}

export interface AgentTargetsResponse {
  current: { address: string } | null;
  targets: AgentTargetItem[];
  unavailable: AgentTargetUnavailable[];
  settings_url: string;
}

export interface AgentSettingsResponse {
  version: string;
  settings: Record<string, unknown>;
}

export interface AgentSettingsPutResponse {
  version?: string;
  changes?: string[];
  code?: string;
  message?: string;
  problems?: Array<{ field: string; message: string }>;
  applied?: string[];
}

export interface AvailableChatItem {
  address: string;
  name: string;
  kind: "dm" | "channel" | "group";
}

export interface AgentSettingsAvailableResponse {
  apps: Record<
    string,
    {
      chats: AvailableChatItem[];
      complete: boolean;
      error: string | null;
    }
  >;
}

export interface AgentCheckTargetRequest {
  address: string;
  purpose: "automation" | string;
}

export interface AgentCheckTargetResponse {
  ok: boolean;
  address: string | null;
  name?: string | null;
  message: string | null;
}

export interface DeliveryDefaultTarget {
  address: string;
  name: string;
  via: "workspace" | "preferred" | "dm";
}

export interface AgentAutomationTargetsResponse {
  apps: Record<
    string,
    {
      chats: AvailableChatItem[];
      /** Required by `web/src/pages/Automations/components/DeliveryPicker.tsx` */
      default: DeliveryDefaultTarget | null;
      default_address: string | null;
      resolves_to: {
        address: string | null;
        name: string | null;
        via: "workspace" | "preferred" | "dm" | null;
      };
      error: string | null;
    }
  >;
}

export interface AgentAutomationOutputPutRequest {
  workspace_id: string;
  platform: string;
  address: string | null;
}

export interface AgentAutomationOutputPutResponse {
  address?: string | null;
  name?: string | null;
  message?: string;
  problems?: Array<{ field: string; message: string }>;
}

export interface AgentAutomationRunStartRequest {
  execution_id: string;
  workspace_id?: string | null;
  automation_name: string;
  entries: string[];
  thread_id?: string | null;
}

export interface AutomationRunTargetRecord {
  entry: string;
  address: string | null;
  name: string | null;
  ok: boolean;
  message: string | null;
  agent_sent?: boolean;
  reached?: boolean;
  via?: "agent" | "fallback" | "notice" | null;
  error?: string | null;
}

export interface AgentAutomationRunFinishRequest {
  status: "completed" | "failed" | "stopped" | "interrupted" | "cancelled";
  thread_id?: string | null;
  run_id?: string | null;
  final_text?: string | null;
  has_personal_integration_data?: boolean;
  final_attempt?: boolean;
}

export interface AgentAutomationRunFinishTargetRow {
  entry: string;
  address: string | null;
  name: string | null;
  reached: boolean;
  via: "agent" | "fallback" | "notice" | null;
  error: string | null;
}

// ---------------------------------------------------------------------------
// Multimodal Content Item (`src/server/models/chat.py:282-314` `ContentItem`)
// ---------------------------------------------------------------------------

/**
 * Matches backend `ContentItem` (`src/server/models/chat.py:282-314` &
 * `src/server/handlers/chat/request_prep.py:362`):
 * - Text item: `{ type: "text", text: string }`
 * - Image item: `{ type: "image", image_url: string }` (data URL string, NOT `{ url }`)
 */
export type ChatContentItem =
  | { type: "text"; text: string }
  | { type: "image"; image_url: string };
