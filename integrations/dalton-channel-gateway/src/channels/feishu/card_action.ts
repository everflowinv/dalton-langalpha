/**
 * Feishu `card.action.trigger` callback handler for interactive approval cards
 * (`docs/dalton/features/channel-phase2.md` §3.2–§3.4).
 *
 * Responsibilities:
 * - Parse `card.action.trigger` v2 callback payloads (operator identity,
 *   `open_message_id`, `open_chat_id`, opaque `dlt:apv:<nonce>:<approve|reject>`).
 * - Forward clicks to backend `POST /api/v1/dalton/channels/internal/action-tokens/consume`
 *   within a 2.2s budget; never decide eligibility in the gateway.
 * - Return synchronous `{ toast }` responses for all clicks and obey the unified
 *   `can_patch_terminal` gate before updating the original card via REST
 *   `im.message.patch` (`patchCardFeishu`).
 * - Hand claimed resumes (`outcome: "claimed" | "in_progress"`) to the generic
 *   core orchestrator callback so the resumed run executes in the background
 *   and patches the terminal card after delivery settles.
 */

import type * as Lark from "@larksuiteoapi/node-sdk";
import {
  type ActionTokenConsumeResponse,
  type BackendClient,
  BackendHttpError,
} from "../../backend-client.js";
import {
  createSequentialQueue,
  type SequentialQueue,
} from "../../shared/keyed-queue.js";
import {
  createSubsystemLogger,
  type SubsystemLogger,
} from "../../shared/logger.js";
import {
  type ApprovalCardLocale,
  type ApprovalResumeClaimEvent,
  type ApprovalTerminalStatus,
  extractClaimedApprovalDecision,
  type PatchApprovalCardTerminalOptions,
  type PatchApprovalCardTerminalResult,
} from "../adapter.js";
import {
  buildFeishuApprovalTerminalCard,
  extractFeishuCardOpenUrl,
  type FeishuApprovalDecision,
  formatFeishuApprovalTerminalStatusText,
  getFeishuApprovalCopy,
  parseFeishuApprovalActionId,
} from "./format.js";
import { patchCardFeishu } from "./send.js";

export const FEISHU_CARD_ACTION_CONSUME_TIMEOUT_MS = 2_200;
const MAX_TRACKED_CARDS = 2_000;

export interface FeishuCardActionToast {
  type: "info" | "success" | "warning" | "error";
  content: string;
}

export interface FeishuCardActionResponse {
  toast: FeishuCardActionToast;
}

export interface ParsedFeishuCardAction {
  operatorOpenId: string;
  operatorName?: string;
  openMessageId: string;
  openChatId?: string;
  approvalNonce: string;
  decision: FeishuApprovalDecision;
  actionId: string;
  callbackToken?: string;
}

export interface FeishuApprovalCardMeta {
  actionLabel?: string;
  summary?: string;
  webUrl?: string | null;
  locale?: ApprovalCardLocale;
  threadId?: string | null;
  runId?: string | null;
  interruptId?: string | null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function readNonEmptyString(value: unknown): string | undefined {
  return typeof value === "string" && value.trim().length > 0
    ? value.trim()
    : undefined;
}

function extractRawActionId(actionValue: unknown): string | undefined {
  if (typeof actionValue === "string") {
    const trimmed = actionValue.trim();
    if (!trimmed) return undefined;
    if (trimmed.startsWith("{")) {
      try {
        const parsed = JSON.parse(trimmed) as unknown;
        if (isRecord(parsed)) {
          return (
            readNonEmptyString(parsed.action_id) ??
            readNonEmptyString(parsed.value)
          );
        }
      } catch {
        return trimmed;
      }
    }
    return trimmed;
  }
  if (isRecord(actionValue)) {
    return (
      readNonEmptyString(actionValue.action_id) ??
      readNonEmptyString(actionValue.value)
    );
  }
  return undefined;
}

/**
 * Parses a Feishu `card.action.trigger` v2 callback event (either wrapped in
 * `{ header, event }` or unwrapped by `Lark.EventDispatcher`) into a validated
 * approval action carrying only the clicker identity, card identifiers, and
 * opaque approval nonce.
 */
export function parseFeishuCardActionEvent(
  rawPayload: unknown,
): ParsedFeishuCardAction | null {
  if (!isRecord(rawPayload)) {
    return null;
  }
  const eventObj = isRecord(rawPayload.event) ? rawPayload.event : rawPayload;
  const operatorObj = isRecord(eventObj.operator)
    ? eventObj.operator
    : undefined;
  const operatorIdObj = isRecord(operatorObj?.operator_id)
    ? operatorObj.operator_id
    : undefined;
  const operatorOpenId =
    readNonEmptyString(operatorObj?.open_id) ??
    readNonEmptyString(operatorIdObj?.open_id);
  if (!operatorOpenId) {
    return null;
  }
  const operatorName =
    readNonEmptyString(operatorObj?.name) ??
    readNonEmptyString(operatorObj?.operator_name);

  const contextObj = isRecord(eventObj.context) ? eventObj.context : undefined;
  const openMessageId =
    readNonEmptyString(contextObj?.open_message_id) ??
    readNonEmptyString(eventObj.open_message_id) ??
    readNonEmptyString(rawPayload.open_message_id);
  if (!openMessageId) {
    return null;
  }
  const openChatId =
    readNonEmptyString(contextObj?.open_chat_id) ??
    readNonEmptyString(eventObj.open_chat_id) ??
    readNonEmptyString(rawPayload.open_chat_id);

  const actionObj = isRecord(eventObj.action) ? eventObj.action : undefined;
  const actionId = extractRawActionId(actionObj?.value);
  if (!actionId) {
    return null;
  }
  const parsedAction = parseFeishuApprovalActionId(actionId);
  if (!parsedAction) {
    return null;
  }

  const callbackToken =
    readNonEmptyString(eventObj.token) ?? readNonEmptyString(rawPayload.token);

  return {
    operatorOpenId,
    ...(operatorName ? { operatorName } : {}),
    openMessageId,
    ...(openChatId ? { openChatId } : {}),
    approvalNonce: parsedAction.token,
    decision: parsedAction.decision,
    actionId,
    ...(callbackToken ? { callbackToken } : {}),
  };
}

export function buildFeishuCardActionErrorToast(
  locale?: ApprovalCardLocale,
): FeishuCardActionResponse {
  return {
    toast: {
      type: "error",
      content: getFeishuApprovalCopy(locale).failed,
    },
  };
}

interface ParsedBackendErrorDetail {
  code?: string;
  message?: string;
  canPatchTerminal: boolean;
  patchAckMode?: "card_results" | "late_card_results" | null;
  settledVia?: string;
  tokenHash?: string;
  claimId?: string;
}

function parseConsumeErrorDetail(body: unknown): ParsedBackendErrorDetail {
  if (!isRecord(body)) {
    return { canPatchTerminal: false };
  }
  const detail = isRecord(body.detail) ? body.detail : body;
  const rawPatchMode = readNonEmptyString(detail.patch_ack_mode);
  const patchAckMode =
    rawPatchMode === "card_results" || rawPatchMode === "late_card_results"
      ? rawPatchMode
      : null;
  return {
    code: readNonEmptyString(detail.code),
    message: readNonEmptyString(detail.message),
    canPatchTerminal: detail.can_patch_terminal === true,
    patchAckMode,
    settledVia: readNonEmptyString(detail.settled_via),
    tokenHash: readNonEmptyString(detail.token_hash),
    claimId: readNonEmptyString(detail.claim_id),
  };
}

function readSummaryMetaFromResponse(
  promptSummary: Record<string, unknown> | null | undefined,
): Partial<FeishuApprovalCardMeta> {
  if (!isRecord(promptSummary)) {
    return {};
  }
  const actionLabel = readNonEmptyString(promptSummary.action_label);
  const summary = readNonEmptyString(promptSummary.summary);
  const webUrl = readNonEmptyString(promptSummary.web_url);
  return {
    ...(actionLabel ? { actionLabel } : {}),
    ...(summary ? { summary } : {}),
    ...(webUrl ? { webUrl } : {}),
  };
}

export interface FeishuCardActionControllerOptions {
  getClient: () => Lark.Client;
  getBackendClient: () => BackendClient | undefined;
  onResumeClaimed?: (claim: ApprovalResumeClaimEvent) => Promise<void>;
  logger?: SubsystemLogger;
  consumeTimeoutMs?: number;
  patchQueue?: SequentialQueue;
}

export class FeishuCardActionController {
  private readonly getClient: () => Lark.Client;
  private readonly getBackendClient: () => BackendClient | undefined;
  private readonly logger: SubsystemLogger;
  private readonly consumeTimeoutMs: number;
  private readonly patchQueue: SequentialQueue;
  private onResumeClaimedHandler?: (
    claim: ApprovalResumeClaimEvent,
  ) => Promise<void>;
  private readonly cardMetaByMessageId = new Map<
    string,
    FeishuApprovalCardMeta
  >();
  private readonly terminalPatchedMessageIds = new Set<string>();
  private readonly userNameByOpenId = new Map<string, string>();

  constructor(options: FeishuCardActionControllerOptions) {
    this.getClient = options.getClient;
    this.getBackendClient = options.getBackendClient;
    this.onResumeClaimedHandler = options.onResumeClaimed;
    this.logger = options.logger ?? createSubsystemLogger("feishu/card-action");
    this.consumeTimeoutMs =
      options.consumeTimeoutMs ?? FEISHU_CARD_ACTION_CONSUME_TIMEOUT_MS;
    this.patchQueue = options.patchQueue ?? createSequentialQueue();
  }

  setOnResumeClaimed(
    handler: (claim: ApprovalResumeClaimEvent) => Promise<void>,
  ): void {
    this.onResumeClaimedHandler = handler;
  }

  rememberCard(messageId: string, meta: FeishuApprovalCardMeta): void {
    const cleanId = messageId.trim();
    if (!cleanId) return;
    this.cardMetaByMessageId.delete(cleanId);
    if (this.cardMetaByMessageId.size >= MAX_TRACKED_CARDS) {
      const oldest = this.cardMetaByMessageId.keys().next().value;
      if (oldest !== undefined) {
        this.cardMetaByMessageId.delete(oldest);
      }
    }
    this.cardMetaByMessageId.set(cleanId, meta);
  }

  rememberUserName(openId: string, name: string | undefined): void {
    const cleanId = openId.trim();
    const cleanName = name?.trim();
    if (!cleanId || !cleanName) return;
    this.userNameByOpenId.delete(cleanId);
    if (this.userNameByOpenId.size >= MAX_TRACKED_CARDS) {
      const oldest = this.userNameByOpenId.keys().next().value;
      if (oldest !== undefined) {
        this.userNameByOpenId.delete(oldest);
      }
    }
    this.userNameByOpenId.set(cleanId, cleanName);
  }

  private markTerminalPatched(messageId: string): void {
    this.terminalPatchedMessageIds.delete(messageId);
    if (this.terminalPatchedMessageIds.size >= MAX_TRACKED_CARDS) {
      const oldest = this.terminalPatchedMessageIds.values().next().value;
      if (oldest !== undefined) {
        this.terminalPatchedMessageIds.delete(oldest);
      }
    }
    this.terminalPatchedMessageIds.add(messageId);
  }

  /**
   * Best-effort lookup of the original card's web link when in-memory metadata
   * is absent (e.g. after a gateway restart when an expired card is clicked).
   */
  private async fetchOriginalCardWebUrl(
    client: Lark.Client,
    messageId: string,
  ): Promise<string | null> {
    const getFn = client.im?.message?.get;
    if (typeof getFn !== "function") {
      return null;
    }
    try {
      const resp = (await getFn.call(client.im.message, {
        path: { message_id: messageId },
        params: { card_msg_content_type: "user_card_content" },
      })) as {
        code?: number;
        data?: { items?: Array<{ body?: { content?: string } }> };
      } | undefined;
      if (resp?.code !== undefined && resp.code !== 0) {
        return null;
      }
      const rawContent = resp?.data?.items?.[0]?.body?.content;
      return typeof rawContent === "string"
        ? extractFeishuCardOpenUrl(rawContent)
        : null;
    } catch {
      return null;
    }
  }

  /**
   * Serializes and deduplicates terminal card updates per `open_message_id`
   * within this gateway process (`channel-phase2.md` §3.4(1)).
   */
  async patchTerminalCard(
    options: PatchApprovalCardTerminalOptions,
  ): Promise<PatchApprovalCardTerminalResult> {
    const cleanMsgId = options.messageId.trim();
    if (!cleanMsgId) {
      return { patchStatus: "deleted", error: "Missing Feishu card message_id" };
    }
    let patchResult: PatchApprovalCardTerminalResult = {
      patchStatus: "patched",
    };
    await this.patchQueue.enqueue(
      `feishu_card_patch:${cleanMsgId}`,
      async () => {
        if (this.terminalPatchedMessageIds.has(cleanMsgId)) {
          patchResult = { patchStatus: "patched" };
          return;
        }
        const stored = this.cardMetaByMessageId.get(cleanMsgId);
        const client = this.getClient();
        let resolvedWebUrl =
          options.webUrl !== undefined ? options.webUrl : stored?.webUrl;
        if (!resolvedWebUrl) {
          resolvedWebUrl = await this.fetchOriginalCardWebUrl(
            client,
            cleanMsgId,
          );
        }
        // For web-fallback terminal states ("expired" / "failed"), NEVER overwrite
        // the original card if its web link cannot be recovered — preserve the
        // original card and report retry so ack does not falsely claim `patched`.
        if (
          (options.status === "expired" || options.status === "failed") &&
          !resolvedWebUrl
        ) {
          this.logger.warn(
            "Preserving original Feishu approval card because web link could not be recovered",
            { messageId: cleanMsgId, status: options.status },
          );
          patchResult = {
            patchStatus: "retry",
            error: "original_web_url_unavailable",
          };
          return;
        }
        const terminalCard = buildFeishuApprovalTerminalCard({
          actionLabel: options.actionLabel ?? stored?.actionLabel,
          summary: options.summary ?? stored?.summary,
          status: options.status,
          actorName: options.actorName,
          settledVia: options.settledVia,
          webUrl: resolvedWebUrl,
          locale: options.locale ?? stored?.locale,
        });
        const res = await patchCardFeishu(client, {
          messageId: cleanMsgId,
          card: terminalCard,
          logger: this.logger,
        });
        if (
          res.patchStatus === "patched" ||
          res.patchStatus === "deleted" ||
          res.patchStatus === "uneditable_expired"
        ) {
          this.markTerminalPatched(cleanMsgId);
        }
        patchResult = {
          patchStatus: res.patchStatus,
          ...(res.error ? { error: res.error } : {}),
        };
      },
    );
    return patchResult;
  }

  /**
   * Runs terminal REST card patching and backend `ack` asynchronously in the
   * background so `card.action.trigger` returns `{ toast }` immediately within
   * Feishu's 3-second callback deadline.
   */
  private scheduleTerminalPatchAndAck(params: {
    patchOptions: PatchApprovalCardTerminalOptions;
    backend: BackendClient;
    patchAckMode?: "card_results" | "late_card_results" | null;
    tokenHash?: string | null;
    threadId?: string | null;
    runId?: string | null;
    interruptId?: string | null;
    claimId?: string | null;
  }): void {
    void (async () => {
      const patchRes = await this.patchTerminalCard(params.patchOptions);
      await this.bestEffortAckCardPatch({
        backend: params.backend,
        patchAckMode: params.patchAckMode ?? null,
        tokenHash: params.tokenHash ?? null,
        patchResult: patchRes,
        threadId: params.threadId ?? null,
        runId: params.runId ?? null,
        interruptId: params.interruptId ?? null,
        claimId: params.claimId ?? null,
      });
    })().catch((err) => {
      this.logger.warn("Background Feishu terminal card patch/ack failed", {
        messageId: params.patchOptions.messageId,
        error: err,
      });
    });
  }

  private async bestEffortAckCardPatch(params: {
    backend: BackendClient;
    patchAckMode?: "card_results" | "late_card_results" | null;
    tokenHash?: string | null;
    patchResult: PatchApprovalCardTerminalResult;
    threadId?: string | null;
    runId?: string | null;
    interruptId?: string | null;
    claimId?: string | null;
  }): Promise<void> {
    const { backend, patchAckMode, tokenHash, patchResult } = params;
    if (!patchAckMode || !tokenHash || !backend.ackInterruptResume) {
      return;
    }
    const item = {
      token_hash: tokenHash,
      patch_status: patchResult.patchStatus,
      ...(patchResult.error ? { error: patchResult.error } : {}),
    };
    try {
      if (patchAckMode === "late_card_results") {
        await backend.ackInterruptResume({
          late_card_results: [item],
        });
      } else if (
        patchAckMode === "card_results" &&
        params.threadId &&
        params.runId &&
        params.interruptId
      ) {
        await backend.ackInterruptResume({
          thread_id: params.threadId,
          run_id: params.runId,
          interrupt_id: params.interruptId,
          ...(params.claimId ? { claim_id: params.claimId } : {}),
          card_results: [item],
        });
      }
    } catch (err) {
      this.logger.warn("Feishu card terminal patch ack failed", {
        patchAckMode,
        tokenHash,
        error: err,
      });
    }
  }

  async handleCardAction(
    rawPayload: unknown,
  ): Promise<FeishuCardActionResponse | void> {
    const parsed = parseFeishuCardActionEvent(rawPayload);
    if (!parsed) {
      this.logger.debug(
        "Ignoring unrecognized or incomplete Feishu card.action.trigger payload",
      );
      return undefined;
    }

    if (parsed.operatorName) {
      this.rememberUserName(parsed.operatorOpenId, parsed.operatorName);
    }
    const storedMeta = this.cardMetaByMessageId.get(parsed.openMessageId);
    const locale = storedMeta?.locale;
    const copy = getFeishuApprovalCopy(locale);

    const backend = this.getBackendClient();
    if (!backend?.consumeActionToken) {
      this.logger.error(
        "BackendClient.consumeActionToken is unavailable for Feishu card action",
        { openMessageId: parsed.openMessageId },
      );
      return buildFeishuCardActionErrorToast(locale);
    }

    let consumeRes: ActionTokenConsumeResponse;
    try {
      consumeRes = await backend.consumeActionToken(
        {
          approval_nonce: parsed.approvalNonce,
          decision: parsed.decision,
          clicker_platform_user_id: parsed.operatorOpenId,
          platform: "feishu",
          ...(parsed.openChatId ? { channel_id: parsed.openChatId } : {}),
          message_id: parsed.openMessageId,
        },
        { timeoutMs: this.consumeTimeoutMs },
      );
    } catch (err) {
      return await this.handleConsumeError({
        err,
        parsed,
        backend,
        storedMeta,
        locale,
      });
    }

    const actorName =
      parsed.operatorName ??
      readNonEmptyString(consumeRes.actor_name) ??
      this.userNameByOpenId.get(parsed.operatorOpenId);
    const summaryFromRes = readSummaryMetaFromResponse(
      consumeRes.prompt_summary,
    );

    // Unified 3-way terminal card patch gate (`channel-phase2.md` §3.4(1)):
    // Only patch the original card via REST when backend confirms `can_patch_terminal === true`.
    // Dispatch patch + ack asynchronously so the callback returns `{ toast }` within Feishu's 3s limit.
    const claimedDecision = extractClaimedApprovalDecision(
      consumeRes.resume_payload,
    );
    if (consumeRes.can_patch_terminal === true) {
      // Never fabricate approved/rejected from the latest click's `parsed.decision`
      // when backend payload lacks an authoritative decision: fall back to Web.
      const terminalStatus: ApprovalTerminalStatus =
        claimedDecision === "approve"
          ? "approved"
          : claimedDecision === "reject"
            ? "rejected"
            : "failed";
      this.scheduleTerminalPatchAndAck({
        patchOptions: {
          messageId: parsed.openMessageId,
          channelId: parsed.openChatId ?? null,
          actionLabel: summaryFromRes.actionLabel ?? storedMeta?.actionLabel,
          summary: summaryFromRes.summary ?? storedMeta?.summary,
          webUrl:
            summaryFromRes.webUrl !== undefined
              ? summaryFromRes.webUrl
              : storedMeta?.webUrl,
          status: terminalStatus,
          actorName: actorName ?? null,
          locale,
        },
        backend,
        patchAckMode: consumeRes.patch_ack_mode ?? null,
        tokenHash: consumeRes.token_hash ?? null,
        threadId: consumeRes.thread_id ?? storedMeta?.threadId ?? null,
        runId: consumeRes.run_id ?? storedMeta?.runId ?? null,
        interruptId: consumeRes.interrupt_id ?? storedMeta?.interruptId ?? null,
        claimId: consumeRes.claim_id ?? null,
      });
      if (terminalStatus === "failed") {
        return {
          toast: {
            type: "warning",
            content: copy.toastPleaseHandleInWeb,
          },
        };
      }
      const statusText = formatFeishuApprovalTerminalStatusText({
        status: terminalStatus,
        actorName: actorName ?? null,
        locale,
      });
      return {
        toast: {
          type: terminalStatus === "approved" ? "success" : "info",
          content: statusText,
        },
      };
    }

    // First claim or idempotent replay while still in progress:
    // Real backend `in_progress` responses omit `thread_id`/`run_id`/`interrupt_id`,
    // so fall back to the IDs remembered when this card was sent.
    const effThreadId = consumeRes.thread_id ?? storedMeta?.threadId ?? null;
    const effRunId = consumeRes.run_id ?? storedMeta?.runId ?? null;
    const effInterruptId =
      consumeRes.interrupt_id ?? storedMeta?.interruptId ?? null;

    // Cross-restart fallback or missing backend-claimed decision: direct user to Web
    // instead of fabricating a decision from the click or returning a false "resuming" toast.
    if (
      !claimedDecision ||
      (!storedMeta &&
        consumeRes.outcome === "in_progress" &&
        (!effThreadId || !effRunId || !effInterruptId))
    ) {
      this.scheduleTerminalPatchAndAck({
        patchOptions: {
          messageId: parsed.openMessageId,
          channelId: parsed.openChatId ?? null,
          actionLabel: summaryFromRes.actionLabel ?? storedMeta?.actionLabel,
          summary: summaryFromRes.summary ?? storedMeta?.summary,
          webUrl:
            summaryFromRes.webUrl !== undefined
              ? summaryFromRes.webUrl
              : storedMeta?.webUrl,
          status: "failed",
          locale,
        },
        backend,
        patchAckMode: consumeRes.patch_ack_mode ?? null,
        tokenHash: consumeRes.token_hash ?? null,
        claimId: consumeRes.claim_id ?? null,
      });
      return {
        toast: {
          type: "warning",
          content: copy.toastPleaseHandleInWeb,
        },
      };
    }

    if (
      this.onResumeClaimedHandler &&
      consumeRes.claim_id &&
      consumeRes.request_key &&
      effThreadId &&
      effRunId &&
      effInterruptId &&
      isRecord(consumeRes.resume_payload)
    ) {
      const claimEvent: ApprovalResumeClaimEvent = {
        platform: "feishu",
        decision: claimedDecision,
        actorPlatformUserId: parsed.operatorOpenId,
        ...(actorName ? { actorName } : {}),
        cardMessageId: parsed.openMessageId,
        ...(parsed.openChatId ? { cardChannelId: parsed.openChatId } : {}),
        claimId: consumeRes.claim_id,
        requestKey: consumeRes.request_key,
        threadId: effThreadId,
        runId: effRunId,
        interruptId: effInterruptId,
        tokenHash: consumeRes.token_hash ?? "",
        resumePayload: consumeRes.resume_payload,
        ...(Array.isArray(consumeRes.card_targets)
          ? { cardTargets: consumeRes.card_targets }
          : {}),
      };
      void this.onResumeClaimedHandler(claimEvent).catch((err) => {
        this.logger.error("Background approval resume handler failed", {
          threadId: claimEvent.threadId,
          runId: claimEvent.runId,
          interruptId: claimEvent.interruptId,
          claimId: claimEvent.claimId,
          error: err,
        });
      });
    }

    return {
      toast: {
        type: "info",
        content: copy.toastRecordedResuming,
      },
    };
  }

  private async handleConsumeError(params: {
    err: unknown;
    parsed: ParsedFeishuCardAction;
    backend: BackendClient;
    storedMeta?: FeishuApprovalCardMeta;
    locale?: ApprovalCardLocale;
  }): Promise<FeishuCardActionResponse> {
    const { err, parsed, backend, storedMeta, locale } = params;
    const copy = getFeishuApprovalCopy(locale);

    if (!(err instanceof BackendHttpError)) {
      this.logger.warn("Feishu card action consume request failed", {
        openMessageId: parsed.openMessageId,
        error: err,
      });
      return buildFeishuCardActionErrorToast(locale);
    }

    const detail = parseConsumeErrorDetail(err.body);
    const code = detail.code ?? "";

    // 403 clicker_mismatch (wrong person clicked): toast only, keep card intact for real initiator.
    if (err.status === 403 && code === "clicker_mismatch") {
      return {
        toast: {
          type: "warning",
          content: copy.toastClickerMismatch,
        },
      };
    }

    // 410 token_expired: schedule async card patch when gate allows, return expired toast immediately.
    if (err.status === 410 || code === "token_expired") {
      if (detail.canPatchTerminal) {
        this.scheduleTerminalPatchAndAck({
          patchOptions: {
            messageId: parsed.openMessageId,
            channelId: parsed.openChatId ?? null,
            status: "expired",
            locale,
          },
          backend,
          patchAckMode: detail.patchAckMode ?? null,
          tokenHash: detail.tokenHash ?? null,
          threadId: storedMeta?.threadId ?? null,
          runId: storedMeta?.runId ?? null,
          interruptId: storedMeta?.interruptId ?? null,
          claimId: detail.claimId ?? null,
        });
      }
      return {
        toast: {
          type: "warning",
          content: copy.expired,
        },
      };
    }

    // 409 interactive_actions_disabled: toast only, preserve card buttons / web link.
    if (err.status === 409 && code === "interactive_actions_disabled") {
      return {
        toast: {
          type: "warning",
          content: copy.toastActionsDisabled,
        },
      };
    }

    // 409 already_settled: respect `can_patch_terminal` gate.
    if (err.status === 409 && code === "already_settled") {
      if (!detail.canPatchTerminal) {
        return {
          toast: {
            type: "info",
            content: copy.toastOtherInProgress,
          },
        };
      }
      this.scheduleTerminalPatchAndAck({
        patchOptions: {
          messageId: parsed.openMessageId,
          channelId: parsed.openChatId ?? null,
          status: "settled_other",
          settledVia: detail.settledVia ?? null,
          locale,
        },
        backend,
        patchAckMode: detail.patchAckMode ?? null,
        tokenHash: detail.tokenHash ?? null,
        threadId: storedMeta?.threadId ?? null,
        runId: storedMeta?.runId ?? null,
        interruptId: storedMeta?.interruptId ?? null,
        claimId: detail.claimId ?? null,
      });
      const settledText = formatFeishuApprovalTerminalStatusText({
        status: "settled_other",
        settledVia: detail.settledVia ?? null,
        locale,
      });
      return {
        toast: {
          type: "info",
          content: settledText,
        },
      };
    }

    // 409 resume_terminal_failed
    if (err.status === 409 && code === "resume_terminal_failed") {
      if (detail.canPatchTerminal) {
        this.scheduleTerminalPatchAndAck({
          patchOptions: {
            messageId: parsed.openMessageId,
            channelId: parsed.openChatId ?? null,
            status: "failed",
            locale,
          },
          backend,
          patchAckMode: detail.patchAckMode ?? null,
          tokenHash: detail.tokenHash ?? null,
          threadId: storedMeta?.threadId ?? null,
          runId: storedMeta?.runId ?? null,
          interruptId: storedMeta?.interruptId ?? null,
          claimId: detail.claimId ?? null,
        });
      }
      return {
        toast: {
          type: "error",
          content: copy.failed,
        },
      };
    }

    if (err.status === 409 && code === "checkpoint_unavailable") {
      return {
        toast: {
          type: "warning",
          content: copy.toastPleaseHandleInWeb,
        },
      };
    }

    if (err.status === 409 && code === "scope_changed") {
      return {
        toast: {
          type: "warning",
          content: copy.toastScopeChanged,
        },
      };
    }

    if (err.status === 409 && code === "interrupt_no_longer_pending") {
      if (detail.canPatchTerminal) {
        this.scheduleTerminalPatchAndAck({
          patchOptions: {
            messageId: parsed.openMessageId,
            channelId: parsed.openChatId ?? null,
            status: "settled_other",
            locale,
          },
          backend,
        });
      }
      return {
        toast: {
          type: "info",
          content: copy.toastInvalidOrStale,
        },
      };
    }

    if (err.status === 403 || err.status === 404 || err.status === 409) {
      return {
        toast: {
          type: "warning",
          content: copy.toastInvalidOrStale,
        },
      };
    }

    this.logger.warn("Feishu card action consume returned server error", {
      status: err.status,
      code,
      openMessageId: parsed.openMessageId,
    });
    return buildFeishuCardActionErrorToast(locale);
  }
}
