import * as Lark from "@larksuiteoapi/node-sdk";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  BackendHttpError,
  HttpBackendClient,
} from "../src/backend-client.js";
import {
  type ApprovalResumeClaimEvent,
  ChannelDeliveryError,
} from "../src/channels/adapter.js";
import {
  FeishuCardActionController,
  parseFeishuCardActionEvent,
} from "../src/channels/feishu/card_action.js";
import {
  buildFeishuApprovalActionId,
  buildFeishuApprovalCard,
  buildFeishuApprovalTerminalCard,
  extractFeishuCardOpenUrl,
  parseFeishuApprovalActionId,
} from "../src/channels/feishu/format.js";
import {
  FeishuChannelAdapter,
  monitorWebSocket,
} from "../src/channels/feishu/monitor.js";
import { loadConfig } from "../src/config.js";
import { createGatewayApp } from "../src/server.js";
import type { ChannelPlatform, InboundChannelEvent } from "../src/types.js";
import {
  createMockBackend,
  createTestHarness,
  makeCompletedTurnSseEvents,
  makeSseEvents,
  RUN_ID,
  TEST_SERVICE_TOKEN,
  type TestHarness,
  THREAD_ID,
  USER_ID,
} from "./helpers.js";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function getApprovalCardButtons(
  card: ReturnType<typeof buildFeishuApprovalCard>,
): {
  approveBtn: Record<string, unknown>;
  rejectBtn: Record<string, unknown>;
} {
  const columnSet = card.body.elements.find(
    (el) => el.tag === "column_set" && Array.isArray(el.columns),
  );
  if (!columnSet || !Array.isArray(columnSet.columns)) {
    throw new Error("Expected column_set element in approval card");
  }
  const firstCol = columnSet.columns[0];
  const secondCol = columnSet.columns[1];
  if (
    !isRecord(firstCol) ||
    !Array.isArray(firstCol.elements) ||
    !isRecord(firstCol.elements[0]) ||
    !isRecord(secondCol) ||
    !Array.isArray(secondCol.elements) ||
    !isRecord(secondCol.elements[0])
  ) {
    throw new Error("Expected approve and reject buttons in column_set");
  }
  return {
    approveBtn: firstCol.elements[0],
    rejectBtn: secondCol.elements[0],
  };
}

function makeSpiedLarkClient(options?: {
  chatIdOnSend?: string | null;
  onPatch?: (messageId: string, content: string) => Promise<void> | void;
  getMessageBody?: (messageId: string) => string | null;
}) {
  const client = new Lark.Client({
    appId: "cli_test",
    appSecret: "sec_test",
  });
  const createdMessages: Array<{
    receive_id_type?: string;
    receive_id?: string;
    msg_type?: string;
    content?: string;
    uuid?: string;
  }> = [];
  const repliedMessages: Array<{
    message_id?: string;
    msg_type?: string;
    content?: string;
    reply_in_thread?: boolean;
    uuid?: string;
  }> = [];
  const patchedMessages: Array<{
    message_id: string;
    content: string;
  }> = [];
  const storedCards = new Map<string, string>();
  let seq = 0;
  const chatIdOnSend =
    options && "chatIdOnSend" in options
      ? options.chatIdOnSend
      : "oc_dm_real_1";

  vi.spyOn(client.im.message, "create").mockImplementation(async (req) => {
    seq += 1;
    const messageId = `om_card_${seq}`;
    createdMessages.push({
      receive_id_type: req?.params?.receive_id_type,
      receive_id: req?.data?.receive_id,
      msg_type: req?.data?.msg_type,
      content: req?.data?.content,
      uuid: req?.data?.uuid,
    });
    if (typeof req?.data?.content === "string") {
      storedCards.set(messageId, req.data.content);
    }
    return {
      code: 0,
      data: {
        message_id: messageId,
        ...(chatIdOnSend ? { chat_id: chatIdOnSend } : {}),
      },
    };
  });

  vi.spyOn(client.im.message, "reply").mockImplementation(async (req) => {
    seq += 1;
    const messageId = `om_card_${seq}`;
    repliedMessages.push({
      message_id: req?.path?.message_id,
      msg_type: req?.data?.msg_type,
      content: req?.data?.content,
      reply_in_thread: req?.data?.reply_in_thread,
      uuid: req?.data?.uuid,
    });
    if (typeof req?.data?.content === "string") {
      storedCards.set(messageId, req.data.content);
    }
    return {
      code: 0,
      data: {
        message_id: messageId,
        ...(chatIdOnSend ? { chat_id: chatIdOnSend } : {}),
      },
    };
  });

  vi.spyOn(client.im.message, "patch").mockImplementation(async (req) => {
    const messageId = req?.path?.message_id ?? "";
    const content = req?.data?.content ?? "";
    if (options?.onPatch) {
      await options.onPatch(messageId, content);
    }
    patchedMessages.push({ message_id: messageId, content });
    return { code: 0 };
  });

  vi.spyOn(client.im.message, "get").mockImplementation(async (req) => {
    const messageId = req?.path?.message_id ?? "";
    const bodyContent =
      options?.getMessageBody?.(messageId) ?? storedCards.get(messageId) ?? null;
    return {
      code: 0,
      data: {
        items: bodyContent ? [{ body: { content: bodyContent } }] : [],
      },
    };
  });

  return { client, createdMessages, repliedMessages, patchedMessages, storedCards };
}

function makeCapturingEventDispatcher() {
  const dispatcher = new Lark.EventDispatcher({});
  const registeredHandlers: Record<
    string,
    (data: unknown) => Promise<unknown> | unknown
  > = {};
  const callOrder: string[] = [];

  const origRegister = dispatcher.register.bind(dispatcher);
  vi.spyOn(dispatcher, "register").mockImplementation((handles) => {
    callOrder.push("register");
    for (const [key, handler] of Object.entries(handles)) {
      if (typeof handler === "function") {
        registeredHandlers[key] = handler as (data: unknown) => Promise<unknown> | unknown;
      }
    }
    return origRegister(handles);
  });

  return { dispatcher, registeredHandlers, callOrder };
}

function makeDmEvent(
  platform: ChannelPlatform,
  messageId: string,
  text = "Run action requiring confirmation",
): InboundChannelEvent {
  return {
    platform,
    platformUserId: platform === "weixin" ? "wx_alice" : "ou_alice",
    platformUsername: "Alice",
    chatType: "dm",
    chatAddress: `${platform}:@me`,
    chatId: platform === "weixin" ? "wx_alice" : "oc_dm_real_1",
    threadScopeKey: platform === "weixin" ? "dm:wx_alice" : "dm:ou_alice",
    messageId,
    text,
  };
}

function makeGroupEvent(
  messageId: string,
  text = "创建工作区",
): InboundChannelEvent {
  return {
    platform: "feishu",
    platformUserId: "ou_alice",
    platformUsername: "Alice",
    chatType: "group",
    chatAddress: "feishu:oc_grp_1",
    chatId: "oc_grp_1",
    threadScopeKey: "chat:oc_grp_1",
    messageId,
    text,
    isGroupTrigger: true,
  };
}

describe("Feishu approval card format (`format.ts`)", () => {
  it("builds Schema 2.0 approval cards with config.update_multi=true, opaque token buttons, and L2 secondary confirm", () => {
    const token = "opaqueNonceToken123456";
    const l1Card = buildFeishuApprovalCard({
      actionLabel: "新建工作区",
      summary: "创建云端工作区 Research-Q4",
      token,
      riskTier: "L1",
      webUrl: "https://app.ginlix.ai/chat/t/1",
    });

    expect(l1Card.schema).toBe("2.0");
    expect(l1Card.config.update_multi).toBe(true);
    expect(l1Card.header?.title.content).toContain("新建工作区");
    expect(l1Card.header?.template).toBe("blue");

    const serialized = JSON.stringify(l1Card);
    expect(serialized).toContain(`dlt:apv:${token}:approve`);
    expect(serialized).toContain(`dlt:apv:${token}:reject`);
    expect(serialized).toContain("https://app.ginlix.ai/chat/t/1");
    expect(extractFeishuCardOpenUrl(serialized)).toBe(
      "https://app.ginlix.ai/chat/t/1",
    );

    const { approveBtn, rejectBtn } = getApprovalCardButtons(l1Card);
    // Button value contains ONLY opaque action_id — no business params
    const approveBehaviors = Array.isArray(approveBtn.behaviors)
      ? approveBtn.behaviors
      : [];
    const rejectBehaviors = Array.isArray(rejectBtn.behaviors)
      ? rejectBtn.behaviors
      : [];
    expect(isRecord(approveBehaviors[0]) ? approveBehaviors[0].value : null).toEqual({
      action_id: `dlt:apv:${token}:approve`,
    });
    expect(isRecord(rejectBehaviors[0]) ? rejectBehaviors[0].value : null).toEqual({
      action_id: `dlt:apv:${token}:reject`,
    });
    expect(approveBtn.confirm).toBeUndefined();

    // L2 card adds Feishu native secondary confirm dialog on approve button
    const l2Card = buildFeishuApprovalCard({
      actionLabel: "删除对话",
      token,
      riskTier: "L2",
      webUrl: "https://app.ginlix.ai/chat/t/2",
    });
    expect(l2Card.config.update_multi).toBe(true);
    expect(l2Card.header?.template).toBe("orange");
    const { approveBtn: l2ApproveBtn } = getApprovalCardButtons(l2Card);
    expect(l2ApproveBtn.confirm).toBeDefined();

    // English locale copy works without hardcoded Chinese
    const enCard = buildFeishuApprovalCard({
      actionLabel: "Delete Thread",
      token,
      riskTier: "L1",
      webUrl: "https://app.ginlix.ai/chat/t/3",
      locale: "en",
    });
    expect(JSON.stringify(enCard)).toContain("Approve");
    expect(JSON.stringify(enCard)).toContain("Reject");
    expect(JSON.stringify(enCard)).toContain("Open in Web");
    expect(JSON.stringify(enCard)).not.toContain("批准");
  });

  it("builds terminal cards with buttons removed and exact localized status labels", () => {
    const approved = buildFeishuApprovalTerminalCard({
      actionLabel: "新建工作区",
      status: "approved",
      actorName: "张三",
      webUrl: "https://app.ginlix.ai/chat/t/1",
    });
    expect(approved.config.update_multi).toBe(true);
    expect(JSON.stringify(approved)).toContain("已由 张三 批准");
    expect(JSON.stringify(approved)).not.toContain('"callback"');

    const rejected = buildFeishuApprovalTerminalCard({
      actionLabel: "删除对话",
      status: "rejected",
    });
    expect(JSON.stringify(rejected)).toContain("已拒绝");
    expect(JSON.stringify(rejected)).not.toContain('"callback"');

    const expired = buildFeishuApprovalTerminalCard({
      actionLabel: "删除对话",
      status: "expired",
      webUrl: "https://app.ginlix.ai/chat/t/1",
    });
    expect(JSON.stringify(expired)).toContain("已过期，请到网页处理");
    expect(JSON.stringify(expired)).toContain("https://app.ginlix.ai/chat/t/1");
    expect(JSON.stringify(expired)).not.toContain('"callback"');

    const failed = buildFeishuApprovalTerminalCard({
      actionLabel: "删除对话",
      status: "failed",
      webUrl: "https://app.ginlix.ai/chat/t/1",
    });
    expect(JSON.stringify(failed)).toContain("处理失败，请到网页处理");
    expect(JSON.stringify(failed)).toContain("https://app.ginlix.ai/chat/t/1");

    expect(
      parseFeishuApprovalActionId(
        buildFeishuApprovalActionId("abcDEF123456_-", "approve"),
      ),
    ).toEqual({ token: "abcDEF123456_-", decision: "approve" });
    expect(parseFeishuApprovalActionId("invalid:action")).toBeNull();
  });
});

describe("Feishu monitor.ts `card.action.trigger` registration & parsing", () => {
  it("registers card.action.trigger on a real EventDispatcher BEFORE wsClient.start and forwards events", async () => {
    const { dispatcher, registeredHandlers, callOrder } =
      makeCapturingEventDispatcher();
    const receivedActions: unknown[] = [];

    const handle = await monitorWebSocket({
      creds: { appId: "cli_test", appSecret: "sec_test" },
      eventDispatcherFactory: () => dispatcher,
      wsClientFactory: () => ({
        start: async () => {
          callOrder.push("wsClient.start");
        },
        close: () => undefined,
      }),
      onEvent: async () => undefined,
      onCardAction: async (raw) => {
        receivedActions.push(raw);
        return { toast: { type: "info", content: "ok" } };
      },
    });

    expect(callOrder).toEqual(["register", "wsClient.start"]);
    expect(typeof registeredHandlers["card.action.trigger"]).toBe("function");

    const samplePayload = {
      operator: { open_id: "ou_alice", name: "Alice" },
      context: { open_message_id: "om_card_1", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:tok123456:approve" } },
    };
    const resp = await registeredHandlers["card.action.trigger"]!(samplePayload);
    expect(receivedActions).toEqual([samplePayload]);
    expect(resp).toEqual({ toast: { type: "info", content: "ok" } });

    await handle.stop();
  });

  it("parses wrapped and unwrapped card.action.trigger v2 payloads", () => {
    const parsed = parseFeishuCardActionEvent({
      header: { event_type: "card.action.trigger" },
      event: {
        operator: { open_id: "ou_alice", name: "张三" },
        context: { open_message_id: "om_msg_99", open_chat_id: "oc_chat_99" },
        action: { value: { action_id: "dlt:apv:nonce_abc12345:reject" } },
        token: "cb_tok_1",
      },
    });
    expect(parsed).toEqual({
      operatorOpenId: "ou_alice",
      operatorName: "张三",
      openMessageId: "om_msg_99",
      openChatId: "oc_chat_99",
      approvalNonce: "nonce_abc12345",
      decision: "reject",
      actionId: "dlt:apv:nonce_abc12345:reject",
      callbackToken: "cb_tok_1",
    });

    expect(
      parseFeishuCardActionEvent({
        operator: { open_id: "ou_alice" },
        context: { open_message_id: "om_1" },
        action: { value: { action_id: "unrelated:btn" } },
      }),
    ).toBeNull();
  });
});

describe("Orchestrator interrupt classification (`mint` -> L1/L2 card vs L3 & error fallback)", () => {
  let h: TestHarness;

  beforeEach(() => {
    h = createTestHarness();
  });

  afterEach(async () => {
    await h.cleanup();
  });

  it("L1 interrupt omits hardcoded pending_interrupt_count, sends DM card with oc_… channel ID, and sends no web-only text", async () => {
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L1",
      risk_tier: "L1",
      action_type: "create_workspace",
      action_labels: { zh: "新建工作区", en: "Create Workspace" },
      token_role: "direct",
      token_hash: "hash_l1_1",
      approval_nonce: "nonce_L1_token_0001",
      token: "nonce_L1_token_0001",
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
      p2p_chat_id: "oc_dm_p2p_1",
      client_msg_uuid: "dlt-card-hash_l1_1",
    });

    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_l1_1",
            kind: "hitl_confirm",
            action_requests: [
              {
                type: "create_workspace",
                name: "create_workspace",
                description: "Create cloud workspace Research-Q4",
                computer_is_own_machine: false,
              },
            ],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(makeDmEvent("feishu", "m_l1_1", "新建工作区"));

    expect(h.backend.mintActionToken).toHaveBeenCalledTimes(1);
    const mintReq = vi.mocked(h.backend.mintActionToken).mock.calls[0]![0];
    expect("pending_interrupt_count" in mintReq).toBe(false);

    expect(h.feishuAdapter.sentApprovalCards).toHaveLength(1);
    expect(h.feishuAdapter.sentApprovalCards[0]).toMatchObject({
      targetAddress: "feishu:user:ou_alice",
      recipientPlatformUserId: "ou_alice",
      actionLabel: "新建工作区",
      token: "nonce_L1_token_0001",
      riskTier: "L1",
      locale: "zh",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    });
    expect(h.feishuAdapter.sentTexts).toHaveLength(0);

    const bindCalls = vi
      .mocked(h.backend.bindActionTokenCard)
      .mock.calls.map((c) => c[0]);
    expect(bindCalls.map((c) => c.phase)).toEqual([
      "prepare_send",
      "confirm_bound",
    ]);
    expect(bindCalls[1]).toMatchObject({
      approval_nonce: "nonce_L1_token_0001",
      phase: "confirm_bound",
      card_channel_id: "oc_dm_p2p_1",
      card_message_id: h.feishuAdapter.sentApprovalCards[0]!.messageId,
    });
    expect(bindCalls[1]?.card_channel_id?.startsWith("oc_")).toBe(true);
  });

  it("L2 interrupt sends L2 approval card with opaque token and passes English locale when conversation is English", async () => {
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L2",
      risk_tier: "L2",
      action_type: "delete_thread",
      action_labels: { zh: "删除对话", en: "Delete Thread" },
      token_role: "direct",
      token_hash: "hash_l2_1",
      approval_nonce: "nonce_L2_token_0002",
      token: "nonce_L2_token_0002",
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
      p2p_chat_id: "oc_dm_p2p_2",
    });

    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_l2_1",
            kind: "hitl_confirm",
            action_requests: [
              {
                type: "delete_thread",
                description: "Delete thread",
              },
            ],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(
      makeDmEvent("feishu", "m_l2_1", "Please delete this thread"),
    );

    expect(h.feishuAdapter.sentApprovalCards).toHaveLength(1);
    expect(h.feishuAdapter.sentApprovalCards[0]).toMatchObject({
      actionLabel: "Delete Thread",
      token: "nonce_L2_token_0002",
      riskTier: "L2",
      locale: "en",
    });
    expect(h.feishuAdapter.sentTexts).toHaveLength(0);
  });

  it("group L1/L2 interrupt sends DM approval card and localized group pointer notice (zh & en)", async () => {
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L1",
      risk_tier: "L1",
      action_type: "create_workspace",
      action_labels: { zh: "新建工作区", en: "Create Workspace" },
      token_role: "direct",
      token_hash: "hash_grp_en",
      approval_nonce: "nonce_grp_en",
      token: "nonce_grp_en",
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
      p2p_chat_id: "oc_dm_p2p_grp",
    });

    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_grp_en",
            kind: "hitl_confirm",
            action_requests: [{ type: "create_workspace" }],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(
      makeGroupEvent("m_grp_en", "Please create a research workspace"),
    );

    expect(h.feishuAdapter.sentApprovalCards).toHaveLength(1);
    expect(h.feishuAdapter.sentApprovalCards[0]?.locale).toBe("en");
    expect(h.feishuAdapter.sentTexts.at(-1)?.text).toContain(
      "A confirmation card has been sent to the initiator via DM",
    );
    expect(h.feishuAdapter.sentTexts.at(-1)?.text).not.toContain("私信");
  });

  it("uses backend-declared action_labels and falls back to generic '确认操作'/'Confirm action' without product tool-name lookup", async () => {
    // 1) Backend declares custom bilingual label -> orchestrator uses it verbatim
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L1",
      risk_tier: "L1",
      action_type: "custom_plugin_action",
      action_labels: { zh: "执行自定义任务", en: "Run Custom Task" },
      token_role: "direct",
      token_hash: "hash_lbl_custom",
      approval_nonce: "nonce_lbl_custom",
      token: "nonce_lbl_custom",
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
      p2p_chat_id: "oc_dm_lbl_1",
    });
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_lbl_1",
            kind: "hitl_confirm",
            action_requests: [{ type: "custom_plugin_action" }],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(
      makeDmEvent("feishu", "m_lbl_1", "Run custom plugin task"),
    );
    expect(h.feishuAdapter.sentApprovalCards[0]?.actionLabel).toBe(
      "Run Custom Task",
    );

    // 2) Backend omits action_labels (even if SSE payload carries action_labels or action_label)
    // -> generic fallback (NO core tool-name lookup and NO SSE-event label trust!)
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L1",
      risk_tier: "L1",
      action_type: "dalton_company_task_write",
      token_role: "direct",
      token_hash: "hash_lbl_generic",
      approval_nonce: "nonce_lbl_generic",
      token: "nonce_lbl_generic",
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
      p2p_chat_id: "oc_dm_lbl_2",
    });
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 2,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_lbl_2",
            kind: "hitl_confirm",
            action_label: "不应被采用的SSE单数标签",
            action_labels: { zh: "不应被采用的SSE标签", en: "Ignored SSE Label" },
            action_requests: [{ type: "dalton_company_task_write" }],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(
      makeDmEvent("feishu", "m_lbl_2", "更新公共任务"),
    );
    expect(h.feishuAdapter.sentApprovalCards[1]?.actionLabel).toBe("确认操作");
  });

  it("L3 interrupt sends web link text using backend mint action_labels and does NOT send an approval card", async () => {
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L3",
      risk_tier: "L3",
      action_type: "delete_workspace",
      action_labels: { zh: "删除工作区", en: "Delete Workspace" },
      reason: "not_in_allowlist",
      token: null,
    });

    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_l3_1",
            kind: "hitl_confirm",
            action_requests: [{ type: "delete_workspace" }],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(makeDmEvent("feishu", "m_l3_1", "删除工作区"));

    expect(h.backend.mintActionToken).toHaveBeenCalledTimes(1);
    expect(h.feishuAdapter.sentApprovalCards).toHaveLength(0);
    expect(h.feishuAdapter.sentTexts.at(-1)?.text).toContain(
      `「删除工作区」需要在网页上确认，请打开：https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    );
  });

  it("falls back to generic web link text when backend mint throws an error", async () => {
    vi.mocked(h.backend.mintActionToken).mockRejectedValueOnce(
      new BackendHttpError("mint 500", 500, { code: "internal_error" }),
    );

    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_mint_fail",
            kind: "hitl_confirm",
            action_requests: [{ type: "create_workspace" }],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(makeDmEvent("feishu", "m_mint_fail", "新建工作区"));

    expect(h.backend.mintActionToken).toHaveBeenCalledTimes(1);
    expect(h.feishuAdapter.sentApprovalCards).toHaveLength(0);
    expect(h.feishuAdapter.sentTexts.at(-1)?.text).toContain(
      `「确认操作」需要在网页上确认，请打开：https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    );
  });

  it("does NOT call send_failed when sendApprovalCard throws uncertain outcome='unknown' (keeps send_in_flight)", async () => {
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L1",
      risk_tier: "L1",
      action_type: "create_workspace",
      token_role: "direct",
      token_hash: "hash_unknown_1",
      approval_nonce: "nonce_unknown_1",
      token: "nonce_unknown_1",
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
      p2p_chat_id: "oc_dm_unknown",
    });

    h.feishuAdapter.setSendApprovalCardBehavior(async () => {
      throw new ChannelDeliveryError("network timeout after POST", {
        outcome: "unknown",
        code: "unavailable",
      });
    });

    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_unknown_1",
            kind: "hitl_confirm",
            action_requests: [{ type: "create_workspace" }],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(makeDmEvent("feishu", "m_unknown_1"));

    const phases = vi
      .mocked(h.backend.bindActionTokenCard)
      .mock.calls.map((c) => c[0].phase);
    expect(phases).toEqual(["prepare_send"]);
    expect(phases).not.toContain("send_failed");
    // Still delivers web link fallback so user is not stranded
    expect(h.feishuAdapter.sentTexts.at(-1)?.text).toContain(
      `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    );
  });

  it("personal Weixin never calls mint or sends button cards and always sends web link", async () => {
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_wx_1",
            kind: "hitl_confirm",
            action_requests: [{ type: "create_workspace" }],
          }),
        },
      ]),
    });

    await h.weixinAdapter.emitInbound(makeDmEvent("weixin", "m_wx_1", "新建工作区"));

    expect("sendApprovalCard" in h.weixinAdapter).toBe(false);
    expect(h.backend.mintActionToken).not.toHaveBeenCalled();
    expect(h.weixinAdapter.sentTexts.at(-1)?.text).toContain(
      `「确认操作」需要在网页上确认，请打开：https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    );
  });
});

describe("Feishu `card_action.ts` callback handling (3s budget, wrong clicker, expired, in_progress, duplicate)", () => {
  it("wrong clicker (403 clicker_mismatch) returns initiator-only toast and does NOT patch card", async () => {
    const { client, patchedMessages } = makeSpiedLarkClient();
    const backend = createMockBackend();
    vi.mocked(backend.consumeActionToken).mockRejectedValueOnce(
      new BackendHttpError("Forbidden", 403, {
        code: "clicker_mismatch",
        can_patch_terminal: false,
        message: "此项操作由发起人本人确认",
      }),
    );

    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
    });
    ctrl.rememberCard("om_card_1", {
      actionLabel: "新建工作区",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    });

    const resp = await ctrl.handleCardAction({
      operator: { open_id: "ou_bob", name: "Bob" },
      context: { open_message_id: "om_card_1", open_chat_id: "oc_grp_1" },
      action: { value: { action_id: "dlt:apv:nonce_abc12345:approve" } },
    });

    expect(resp).toEqual({
      toast: { type: "warning", content: "此项操作由发起人本人确认" },
    });
    expect(patchedMessages).toHaveLength(0);
    expect(backend.consumeActionToken).toHaveBeenCalledWith(
      expect.objectContaining({
        approval_nonce: "nonce_abc12345",
        decision: "approve",
        clicker_platform_user_id: "ou_bob",
        platform: "feishu",
        channel_id: "oc_grp_1",
        message_id: "om_card_1",
      }),
      expect.any(Object),
    );
  });

  it("returns toast IMMEDIATELY without waiting for slow im.message.patch or ack (3s callback budget)", async () => {
    let releasePatch!: () => void;
    const patchGate = new Promise<void>((resolve) => {
      releasePatch = resolve;
    });
    let patchStarted = false;

    const { client, patchedMessages } = makeSpiedLarkClient({
      onPatch: async () => {
        patchStarted = true;
        await patchGate;
      },
    });
    const backend = createMockBackend();
    vi.mocked(backend.consumeActionToken).mockRejectedValueOnce(
      new BackendHttpError("Gone", 410, {
        code: "token_expired",
        can_patch_terminal: true,
        patch_ack_mode: "late_card_results",
        token_hash: "hash_slow_patch",
      }),
    );

    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
    });
    ctrl.rememberCard("om_card_slow", {
      actionLabel: "删除对话",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    });

    // handleCardAction MUST resolve while patchGate is still blocked!
    const resp = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "Alice" },
      context: { open_message_id: "om_card_slow", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:nonce_slow_1:approve" } },
    });
    expect(resp).toEqual({
      toast: { type: "warning", content: "已过期，请到网页处理" },
    });
    expect(patchedMessages).toHaveLength(0);
    expect(backend.ackInterruptResume).not.toHaveBeenCalled();

    // Release the slow patch and confirm background patch + ack finish cleanly
    await vi.waitFor(() => {
      expect(patchStarted).toBe(true);
    });
    releasePatch();

    await vi.waitFor(() => {
      expect(patchedMessages).toHaveLength(1);
      expect(backend.ackInterruptResume).toHaveBeenCalledTimes(1);
    });
    expect(patchedMessages[0]!.content).toContain("已过期，请到网页处理");
    expect(patchedMessages[0]!.content).toContain(
      `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    );
    expect(backend.ackInterruptResume).toHaveBeenCalledWith({
      late_card_results: [
        { token_hash: "hash_slow_patch", patch_status: "patched" },
      ],
    });
  });

  it("410 token_expired after restart (no storedMeta, no backend web_url) preserves original card web link via im.message.get", async () => {
    const originalCard = buildFeishuApprovalCard({
      actionLabel: "删除对话",
      token: "nonce_restart_exp",
      riskTier: "L2",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    });
    const { client, patchedMessages } = makeSpiedLarkClient({
      getMessageBody: (id) =>
        id === "om_card_after_restart" ? JSON.stringify(originalCard) : null,
    });
    const backend = createMockBackend();
    vi.mocked(backend.consumeActionToken).mockRejectedValueOnce(
      new BackendHttpError("Gone", 410, {
        code: "token_expired",
        can_patch_terminal: true,
        patch_ack_mode: "late_card_results",
        token_hash: "hash_restart_exp",
      }),
    );

    // Fresh controller (simulating gateway restart — no rememberCard metadata!)
    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
    });

    const resp = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "Alice" },
      context: {
        open_message_id: "om_card_after_restart",
        open_chat_id: "oc_dm_real_1",
      },
      action: { value: { action_id: "dlt:apv:nonce_restart_exp:approve" } },
    });
    expect(resp).toEqual({
      toast: { type: "warning", content: "已过期，请到网页处理" },
    });

    await vi.waitFor(() => {
      expect(patchedMessages).toHaveLength(1);
    });
    expect(patchedMessages[0]!.content).toContain("已过期，请到网页处理");
    expect(patchedMessages[0]!.content).toContain(
      `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    );
    expect(patchedMessages[0]!.content).not.toContain('"callback"');
  });

  it("410 token_expired after restart when im.message.get fails preserves original card and reports retry (NOT patched)", async () => {
    const { client, patchedMessages } = makeSpiedLarkClient({
      getMessageBody: () => {
        throw new Error("Feishu im.message.get 500");
      },
    });
    const backend = createMockBackend();
    vi.mocked(backend.consumeActionToken).mockRejectedValueOnce(
      new BackendHttpError("Gone", 410, {
        code: "token_expired",
        can_patch_terminal: true,
        patch_ack_mode: "late_card_results",
        token_hash: "hash_restart_get_fail",
      }),
    );

    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
    });

    const resp = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "Alice" },
      context: {
        open_message_id: "om_card_get_fail",
        open_chat_id: "oc_dm_real_1",
      },
      action: { value: { action_id: "dlt:apv:nonce_get_fail:approve" } },
    });
    expect(resp).toEqual({
      toast: { type: "warning", content: "已过期，请到网页处理" },
    });

    await vi.waitFor(() => {
      expect(backend.ackInterruptResume).toHaveBeenCalledTimes(1);
    });
    expect(patchedMessages).toHaveLength(0);
    expect(backend.ackInterruptResume).toHaveBeenCalledWith({
      late_card_results: [
        expect.objectContaining({
          token_hash: "hash_restart_get_fail",
          patch_status: "retry",
        }),
      ],
    });
  });

  it("cross-restart in_progress without storedMeta and without 3 IDs returns web-fallback toast and patches only if web link recoverable", async () => {
    const originalCard = buildFeishuApprovalCard({
      actionLabel: "新建工作区",
      token: "nonce_xrestart_1",
      riskTier: "L1",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    });
    const { client, patchedMessages } = makeSpiedLarkClient({
      getMessageBody: (id) =>
        id === "om_xrestart_with_url" ? JSON.stringify(originalCard) : null,
    });
    const backend = createMockBackend();
    const claimedEvents: ApprovalResumeClaimEvent[] = [];
    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
      onResumeClaimed: async (c) => {
        claimedEvents.push(c);
      },
    });

    // Case A: recoverable original web URL -> toast "请到网页处理" + terminal card with web link
    vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
      ok: true,
      idempotent_replay: true,
      outcome: "in_progress",
      can_patch_terminal: false,
      patch_ack_mode: null,
      claim_id: "claim-xrestart-1",
      request_key: "req-xrestart-1",
      resume_payload: {
        hitl_response: { int_x: { decisions: [{ type: "approve" }] } },
      },
      token_hash: "hash_xrestart_1",
    });

    const respWithUrl = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "Alice" },
      context: {
        open_message_id: "om_xrestart_with_url",
        open_chat_id: "oc_dm_real_1",
      },
      action: { value: { action_id: "dlt:apv:nonce_xrestart_1:approve" } },
    });
    expect(respWithUrl).toEqual({
      toast: { type: "warning", content: "请到网页处理" },
    });
    expect(claimedEvents).toHaveLength(0);
    await vi.waitFor(() => {
      expect(patchedMessages).toHaveLength(1);
    });
    expect(patchedMessages[0]!.content).toContain("处理失败，请到网页处理");
    expect(patchedMessages[0]!.content).toContain(
      `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
    );

    // Case B: unrecoverable web URL -> toast "请到网页处理", original card preserved untouched
    vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
      ok: true,
      idempotent_replay: true,
      outcome: "in_progress",
      can_patch_terminal: false,
      patch_ack_mode: null,
      claim_id: "claim-xrestart-2",
      request_key: "req-xrestart-2",
      resume_payload: {
        hitl_response: { int_x2: { decisions: [{ type: "approve" }] } },
      },
      token_hash: "hash_xrestart_2",
    });
    const respNoUrl = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "Alice" },
      context: {
        open_message_id: "om_xrestart_no_url",
        open_chat_id: "oc_dm_real_1",
      },
      action: { value: { action_id: "dlt:apv:nonce_xrestart_2:approve" } },
    });
    expect(respNoUrl).toEqual({
      toast: { type: "warning", content: "请到网页处理" },
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(patchedMessages).toHaveLength(1);
  });

  it("opposite-decision in_progress replay uses backend's claimed decision (NOT latest click's decision)", async () => {
    const { client } = makeSpiedLarkClient();
    const backend = createMockBackend();
    const claimedEvents: ApprovalResumeClaimEvent[] = [];
    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
      onResumeClaimed: async (c) => {
        claimedEvents.push(c);
      },
    });
    ctrl.rememberCard("om_opposite_1", {
      actionLabel: "新建工作区",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
      threadId: THREAD_ID,
      runId: RUN_ID,
      interruptId: "int_opp_1",
    });

    // Backend originally claimed "reject"; user clicks "approve" on retry!
    vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
      ok: true,
      idempotent_replay: true,
      outcome: "in_progress",
      can_patch_terminal: false,
      patch_ack_mode: null,
      claim_id: "claim-opp-1",
      request_key: "req-opp-1",
      resume_payload: {
        hitl_response: { int_opp_1: { decisions: [{ type: "reject" }] } },
      },
      token_hash: "hash_opp_1",
    });

    await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "Alice" },
      context: { open_message_id: "om_opposite_1", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:nonce_opp_1:approve" } },
    });

    await vi.waitFor(() => {
      expect(claimedEvents).toHaveLength(1);
    });
    expect(claimedEvents[0]!.decision).toBe("reject");
  });

  it("missing backend decision in resume_payload NEVER falls back to clicked decision (fails to Web instead)", async () => {
    const { client, patchedMessages } = makeSpiedLarkClient();
    const backend = createMockBackend();
    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
    });
    ctrl.rememberCard("om_no_dec_1", {
      actionLabel: "确认操作",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
      threadId: THREAD_ID,
      runId: RUN_ID,
      interruptId: "int_no_dec_1",
    });

    // can_patch_terminal=true with empty resume_payload while user clicked "approve"
    vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
      ok: true,
      idempotent_replay: true,
      outcome: "completed",
      can_patch_terminal: true,
      patch_ack_mode: "card_results",
      claim_id: "claim-no-dec-1",
      request_key: "req-no-dec-1",
      resume_payload: {},
      token_hash: "hash_no_dec_1",
    });

    const resp = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "Alice" },
      context: { open_message_id: "om_no_dec_1", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:nonce_no_dec_1:approve" } },
    });
    expect(resp).toEqual({
      toast: { type: "warning", content: "请到网页处理" },
    });
    await vi.waitFor(() => {
      expect(patchedMessages).toHaveLength(1);
    });
    expect(patchedMessages[0]!.content).toContain("处理失败，请到网页处理");
    expect(patchedMessages[0]!.content).not.toContain("已批准");
    expect(patchedMessages[0]!.content).not.toContain("已由");
  });

  it("in_progress replay WITHOUT thread_id/run_id/interrupt_id resolves IDs from rememberCard; duplicate clicks dedupe REST patches", async () => {
    const { client, patchedMessages } = makeSpiedLarkClient();
    const backend = createMockBackend();
    const claimedEvents: ApprovalResumeClaimEvent[] = [];

    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
      onResumeClaimed: async (claim) => {
        claimedEvents.push(claim);
      },
    });
    ctrl.rememberCard("om_card_dup", {
      actionLabel: "新建工作区",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
      threadId: THREAD_ID,
      runId: RUN_ID,
      interruptId: "int_dup_1",
    });

    // Click 1: real backend in_progress includes resume_payload and omits thread_id, run_id, interrupt_id!
    vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
      ok: true,
      idempotent_replay: true,
      outcome: "in_progress",
      can_patch_terminal: false,
      patch_ack_mode: null,
      claim_id: "claim-1",
      request_key: "req-1",
      resume_payload: {
        hitl_response: { int_dup_1: { decisions: [{ type: "approve" }] } },
      },
      token_hash: "hash_dup_1",
    });

    const resp1 = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "张三" },
      context: { open_message_id: "om_card_dup", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:nonce_dup_001:approve" } },
    });
    expect(resp1).toEqual({
      toast: { type: "info", content: "已记录，正在恢复执行…" },
    });
    expect(patchedMessages).toHaveLength(0);
    await vi.waitFor(() => {
      expect(claimedEvents).toHaveLength(1);
    });
    expect(claimedEvents[0]).toMatchObject({
      threadId: THREAD_ID,
      runId: RUN_ID,
      interruptId: "int_dup_1",
      claimId: "claim-1",
    });

    // Click 2: real backend completed replay includes resume_payload and omits thread_id/run_id/interrupt_id
    vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
      ok: true,
      idempotent_replay: true,
      outcome: "completed",
      can_patch_terminal: true,
      patch_ack_mode: "card_results",
      claim_id: "claim-1",
      request_key: "req-1",
      resume_payload: {
        hitl_response: { int_dup_1: { decisions: [{ type: "approve" }] } },
      },
      token_hash: "hash_dup_1",
    });

    const resp2 = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "张三" },
      context: { open_message_id: "om_card_dup", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:nonce_dup_001:approve" } },
    });
    expect(resp2).toEqual({
      toast: { type: "success", content: "已由 张三 批准" },
    });
    await vi.waitFor(() => {
      expect(patchedMessages).toHaveLength(1);
    });
    expect(patchedMessages[0]!.content).toContain("已由 张三 批准");
    expect(patchedMessages[0]!.content).not.toContain('"callback"');
    await vi.waitFor(() => {
      expect(backend.ackInterruptResume).toHaveBeenCalledWith(
        expect.objectContaining({
          thread_id: THREAD_ID,
          run_id: RUN_ID,
          interrupt_id: "int_dup_1",
          card_results: [{ token_hash: "hash_dup_1", patch_status: "patched" }],
        }),
      );
    });

    // Click 3: already_settled on same open_message_id -> in-process dedupe skips duplicate im.message.patch!
    vi.mocked(backend.consumeActionToken).mockRejectedValueOnce(
      new BackendHttpError("Conflict", 409, {
        code: "already_settled",
        settled_via: "channel_button",
        can_patch_terminal: true,
        patch_ack_mode: "card_results",
        token_hash: "hash_dup_1",
      }),
    );
    const resp3 = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice", name: "张三" },
      context: { open_message_id: "om_card_dup", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:nonce_dup_001:approve" } },
    });
    expect(resp3).toEqual({ toast: { type: "info", content: "已处理" } });
    // Yield microtasks to verify no second patch fires
    await new Promise((r) => setTimeout(r, 10));
    expect(patchedMessages).toHaveLength(1);
  });

  it("409 already_settled respects gate: web-settled with can_patch_terminal=false keeps card, true patches card asynchronously", async () => {
    const { client, patchedMessages } = makeSpiedLarkClient();
    const backend = createMockBackend();
    const ctrl = new FeishuCardActionController({
      getClient: () => client,
      getBackendClient: () => backend,
    });

    vi.mocked(backend.consumeActionToken).mockRejectedValueOnce(
      new BackendHttpError("Conflict", 409, {
        code: "already_settled",
        settled_via: "web",
        can_patch_terminal: false,
      }),
    );
    const respPending = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice" },
      context: { open_message_id: "om_web_1", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:nonce_web_001:approve" } },
    });
    expect(respPending).toEqual({
      toast: { type: "info", content: "该请求正在其他入口处理中，请稍候" },
    });
    expect(patchedMessages).toHaveLength(0);

    vi.mocked(backend.consumeActionToken).mockRejectedValueOnce(
      new BackendHttpError("Conflict", 409, {
        code: "already_settled",
        settled_via: "web",
        can_patch_terminal: true,
        patch_ack_mode: "late_card_results",
        token_hash: "hash_web_1",
      }),
    );
    const respSettled = await ctrl.handleCardAction({
      operator: { open_id: "ou_alice" },
      context: { open_message_id: "om_web_1", open_chat_id: "oc_dm_real_1" },
      action: { value: { action_id: "dlt:apv:nonce_web_001:approve" } },
    });
    expect(respSettled).toEqual({
      toast: { type: "info", content: "已在网页端处理" },
    });
    await vi.waitFor(() => {
      expect(patchedMessages).toHaveLength(1);
    });
    expect(patchedMessages[0]!.content).toContain("已在网页端处理");
  });
});

describe("End-to-end FeishuChannelAdapter + Orchestrator (real EventDispatcher & spied Lark.Client)", () => {
  function createRealFeishuApp(options?: {
    chatIdOnSend?: string | null;
  }) {
    const lark = makeSpiedLarkClient({
      chatIdOnSend: options?.chatIdOnSend,
    });
    const { dispatcher, registeredHandlers } = makeCapturingEventDispatcher();
    const backend = createMockBackend();
    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      WEB_BASE_URL: "https://app.ginlix.ai",
    });

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_test",
      appSecret: "sec_test",
      botOpenId: "ou_bot",
      client: lark.client,
      eventDispatcherFactory: () => dispatcher,
      wsClientFactory: () => ({
        start: async () => undefined,
        close: () => undefined,
      }),
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map([["feishu", feishuAdapter]]),
    });

    return { app, backend, feishuAdapter, lark, registeredHandlers };
  }

  it("binds DM card with real oc_… chat_id, sends X-Channel-Resume-Claim-Id on resume, and patches approve & reject terminal cards", async () => {
    const { app, backend, feishuAdapter, lark, registeredHandlers } =
      createRealFeishuApp({ chatIdOnSend: "oc_dm_from_feishu_receipt" });

    await feishuAdapter.start();
    try {
      const triggerCardAction = registeredHandlers["card.action.trigger"]!;
      expect(typeof triggerCardAction).toBe("function");

      // 1. Trigger L1 interrupt -> FeishuChannelAdapter sends interactive card
      vi.mocked(backend.mintActionToken).mockResolvedValueOnce({
        ok: true,
        interactive_enabled: true,
        effective_tier: "L1",
        risk_tier: "L1",
        action_type: "create_workspace",
        token_role: "direct",
        token_hash: "hash_e2e_approve",
        approval_nonce: "nonce_e2e_approve",
        token: "nonce_e2e_approve",
        card_chat_type: "dm",
        card_delivery_address: "feishu:user:ou_alice",
        p2p_chat_id: "oc_dm_from_mint_fallback",
        client_msg_uuid: "uuid-e2e-1",
      });
      vi.mocked(backend.appendThreadMessages)
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeSseEvents([
            {
              event: "metadata",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: RUN_ID,
                turn_index: 1,
              }),
            },
            {
              event: "interrupt",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: RUN_ID,
                interrupt_id: "int_e2e_1",
                kind: "hitl_confirm",
                action_requests: [
                  {
                    type: "create_workspace",
                    description: "Create Research workspace",
                  },
                ],
              }),
            },
          ]),
        })
        // 2. Resumed turn after approve click
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeCompletedTurnSseEvents({
            content: "Workspace Research has been created.",
          }),
        });

      await app.orchestrator.handleInboundEvent(
        makeDmEvent("feishu", "m_e2e_1", "新建工作区"),
      );

      expect(lark.repliedMessages.length + lark.createdMessages.length).toBe(1);
      const sentCardRaw =
        lark.repliedMessages[0]?.content ?? lark.createdMessages[0]?.content ?? "";
      expect(sentCardRaw).toContain('"update_multi":true');
      expect(sentCardRaw).toContain("dlt:apv:nonce_e2e_approve:approve");
      expect(sentCardRaw).toContain("dlt:apv:nonce_e2e_approve:reject");

      // Verify confirm_bound bound the real oc_… chat_id from Feishu receipt (NEVER ou_…)
      const confirmBound = vi
        .mocked(backend.bindActionTokenCard)
        .mock.calls.map((c) => c[0])
        .find((c) => c.phase === "confirm_bound");
      expect(confirmBound).toMatchObject({
        phase: "confirm_bound",
        card_channel_id: "oc_dm_from_feishu_receipt",
        card_message_id: "om_card_1",
      });
      expect(confirmBound?.card_channel_id?.startsWith("oc_")).toBe(true);

      // 3. Simulate Feishu card.action.trigger approve callback via real EventDispatcher handler
      vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
        ok: true,
        idempotent_replay: false,
        outcome: "claimed",
        can_patch_terminal: false,
        patch_ack_mode: null,
        claim_id: "claim-e2e-1",
        request_key: "11111111-1111-5111-8111-111111111111",
        thread_id: THREAD_ID,
        run_id: RUN_ID,
        interrupt_id: "int_e2e_1",
        resume_payload: {
          hitl_response: {
            int_e2e_1: { decisions: [{ type: "approve" }] },
          },
        },
        token_hash: "hash_e2e_approve",
      });

      const toastResp = await triggerCardAction({
        operator: { open_id: "ou_alice", name: "Alice" },
        context: {
          open_message_id: "om_card_1",
          open_chat_id: "oc_dm_from_feishu_receipt",
        },
        action: { value: { action_id: "dlt:apv:nonce_e2e_approve:approve" } },
      });
      expect(toastResp).toEqual({
        toast: { type: "info", content: "已记录，正在恢复执行…" },
      });

      await vi.waitFor(() => {
        expect(lark.patchedMessages.length).toBeGreaterThanOrEqual(1);
      });
      expect(lark.patchedMessages[0]!.message_id).toBe("om_card_1");
      expect(lark.patchedMessages[0]!.content).toContain("已由 Alice 批准");
      expect(lark.patchedMessages[0]!.content).not.toContain('"callback"');

      // Verify resume request carried X-Channel-Resume-Claim-Id header!
      const resumeCall = backend.appendCalls.at(-1);
      expect(resumeCall?.headers).toEqual({
        "X-Channel-Resume-Claim-Id": "claim-e2e-1",
      });
      expect(resumeCall?.payload.hitl_response).toEqual({
        int_e2e_1: { decisions: [{ type: "approve" }] },
      });

      // 4. Reject flow: trigger second interrupt and click reject
      vi.mocked(backend.mintActionToken).mockResolvedValueOnce({
        ok: true,
        interactive_enabled: true,
        effective_tier: "L2",
        risk_tier: "L2",
        action_type: "delete_thread",
        token_role: "direct",
        token_hash: "hash_e2e_reject",
        approval_nonce: "nonce_e2e_reject",
        token: "nonce_e2e_reject",
        card_chat_type: "dm",
        card_delivery_address: "feishu:user:ou_alice",
        p2p_chat_id: "oc_dm_from_mint_fallback",
      });
      vi.mocked(backend.appendThreadMessages)
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeSseEvents([
            {
              event: "metadata",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: "run_e2e_reject",
                turn_index: 2,
              }),
            },
            {
              event: "interrupt",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: "run_e2e_reject",
                interrupt_id: "int_e2e_2",
                kind: "hitl_confirm",
                action_requests: [{ type: "delete_thread" }],
              }),
            },
          ]),
        })
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeCompletedTurnSseEvents({ content: "Cancelled deletion." }),
        });

      await app.orchestrator.handleInboundEvent(
        makeDmEvent("feishu", "m_e2e_2", "删除对话"),
      );

      const secondCardId = `om_card_${lark.repliedMessages.length + lark.createdMessages.length}`;
      vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
        ok: true,
        idempotent_replay: false,
        outcome: "claimed",
        can_patch_terminal: false,
        patch_ack_mode: null,
        claim_id: "claim-e2e-2",
        request_key: "22222222-2222-5222-8222-222222222222",
        thread_id: THREAD_ID,
        run_id: "run_e2e_reject",
        interrupt_id: "int_e2e_2",
        resume_payload: {
          hitl_response: {
            int_e2e_2: { decisions: [{ type: "reject" }] },
          },
        },
        token_hash: "hash_e2e_reject",
      });

      await triggerCardAction({
        operator: { open_id: "ou_alice", name: "Alice" },
        context: {
          open_message_id: secondCardId,
          open_chat_id: "oc_dm_from_feishu_receipt",
        },
        action: { value: { action_id: "dlt:apv:nonce_e2e_reject:reject" } },
      });

      await vi.waitFor(() => {
        expect(
          lark.patchedMessages.some((m) => m.message_id === secondCardId),
        ).toBe(true);
      });
      const rejectPatch = lark.patchedMessages.find(
        (m) => m.message_id === secondCardId,
      )!;
      expect(rejectPatch.content).toContain("已拒绝");
      expect(rejectPatch.content).not.toContain('"callback"');
    } finally {
      await app.stop();
    }
  });

  it("falls back to mint p2p_chat_id (oc_…) when Feishu receipt omits data.chat_id, and NEVER binds ou_…", async () => {
    const { app, backend, feishuAdapter } = createRealFeishuApp({
      chatIdOnSend: null,
    });
    await feishuAdapter.start();
    try {
      vi.mocked(backend.mintActionToken).mockResolvedValueOnce({
        ok: true,
        interactive_enabled: true,
        effective_tier: "L1",
        risk_tier: "L1",
        action_type: "create_workspace",
        token_role: "direct",
        token_hash: "hash_p2p_fallback",
        approval_nonce: "nonce_p2p_fallback",
        token: "nonce_p2p_fallback",
        card_chat_type: "dm",
        card_delivery_address: "feishu:user:ou_alice",
        p2p_chat_id: "oc_dm_p2p_fallback_99",
      });
      vi.mocked(backend.appendThreadMessages).mockResolvedValueOnce({
        status: 200,
        isSse: true,
        events: makeSseEvents([
          {
            event: "metadata",
            data: JSON.stringify({
              thread_id: THREAD_ID,
              run_id: RUN_ID,
              turn_index: 1,
            }),
          },
          {
            event: "interrupt",
            data: JSON.stringify({
              thread_id: THREAD_ID,
              run_id: RUN_ID,
              interrupt_id: "int_p2p_1",
              kind: "hitl_confirm",
              action_requests: [{ type: "create_workspace" }],
            }),
          },
        ]),
      });

      await app.orchestrator.handleInboundEvent(
        makeDmEvent("feishu", "m_p2p_1", "新建工作区"),
      );

      const confirmBound = vi
        .mocked(backend.bindActionTokenCard)
        .mock.calls.map((c) => c[0])
        .find((c) => c.phase === "confirm_bound");
      expect(confirmBound?.card_channel_id).toBe("oc_dm_p2p_fallback_99");
      expect(confirmBound?.card_channel_id?.startsWith("oc_")).toBe(true);
    } finally {
      await app.stop();
    }
  });

  it("after gateway restart (missing cardCtx), clicking approve NEVER writes '已批准'; reports terminal_failed and patches failed card", async () => {
    const { app, backend, feishuAdapter, lark, registeredHandlers } =
      createRealFeishuApp();
    await feishuAdapter.start();
    try {
      const triggerCardAction = registeredHandlers["card.action.trigger"]!;
      // Notice: we did NOT send the card in this process -> orchestrator has NO cardCtx in memory!
      vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
        ok: true,
        idempotent_replay: false,
        outcome: "claimed",
        can_patch_terminal: false,
        patch_ack_mode: null,
        claim_id: "claim-after-restart",
        request_key: "33333333-3333-5333-8333-333333333333",
        thread_id: THREAD_ID,
        run_id: RUN_ID,
        interrupt_id: "int_restarted",
        resume_payload: {
          hitl_response: {
            int_restarted: { decisions: [{ type: "approve" }] },
          },
        },
        token_hash: "hash_after_restart",
      });

      await triggerCardAction({
        operator: { open_id: "ou_alice", name: "Alice" },
        context: {
          open_message_id: "om_restarted_card",
          open_chat_id: "oc_dm_real_1",
        },
        action: { value: { action_id: "dlt:apv:nonce_restarted:approve" } },
      });

      await vi.waitFor(() => {
        expect(lark.patchedMessages).toHaveLength(1);
      });
      expect(lark.patchedMessages[0]!.content).toContain("处理失败，请到网页处理");
      expect(lark.patchedMessages[0]!.content).toContain(
        `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
      );
      expect(lark.patchedMessages[0]!.content).not.toContain("已批准");
      expect(lark.patchedMessages[0]!.content).not.toContain("已由");
      expect(backend.appendCalls).toHaveLength(0);
      expect(backend.ackInterruptResume).toHaveBeenCalledWith(
        expect.objectContaining({
          thread_id: THREAD_ID,
          run_id: RUN_ID,
          interrupt_id: "int_restarted",
          claim_id: "claim-after-restart",
          outcome: "terminal_failed",
        }),
      );
    } finally {
      await app.stop();
    }
  });

  it("when resumed stream lacks run_end or settle_delivery returns 409, NEVER writes '已批准' and reports terminal_failed", async () => {
    const { app, backend, feishuAdapter, lark, registeredHandlers } =
      createRealFeishuApp();
    await feishuAdapter.start();
    try {
      const triggerCardAction = registeredHandlers["card.action.trigger"]!;

      // Send card first so cardCtx exists in memory
      vi.mocked(backend.mintActionToken).mockResolvedValueOnce({
        ok: true,
        interactive_enabled: true,
        effective_tier: "L1",
        risk_tier: "L1",
        action_type: "create_workspace",
        token_role: "direct",
        token_hash: "hash_409_settle",
        approval_nonce: "nonce_409_settle",
        token: "nonce_409_settle",
        card_chat_type: "dm",
        card_delivery_address: "feishu:user:ou_alice",
        p2p_chat_id: "oc_dm_real_1",
      });
      vi.mocked(backend.appendThreadMessages)
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeSseEvents([
            {
              event: "metadata",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: RUN_ID,
                turn_index: 1,
              }),
            },
            {
              event: "interrupt",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: RUN_ID,
                interrupt_id: "int_409_1",
                kind: "hitl_confirm",
                action_requests: [{ type: "create_workspace" }],
              }),
            },
          ]),
        })
        // Resumed SSE completes, BUT backend ack(settle_delivery: true) rejects with 409!
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeCompletedTurnSseEvents({ content: "Done" }),
        });

      await app.orchestrator.handleInboundEvent(
        makeDmEvent("feishu", "m_409_1", "新建工作区"),
      );

      vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
        ok: true,
        idempotent_replay: false,
        outcome: "claimed",
        can_patch_terminal: false,
        patch_ack_mode: null,
        claim_id: "claim-409-1",
        request_key: "44444444-4444-5444-8444-444444444444",
        thread_id: THREAD_ID,
        run_id: RUN_ID,
        interrupt_id: "int_409_1",
        resume_payload: {
          hitl_response: { int_409_1: { decisions: [{ type: "approve" }] } },
        },
        token_hash: "hash_409_settle",
      });

      vi.mocked(backend.ackInterruptResume)
        .mockRejectedValueOnce(
          new BackendHttpError("Conflict", 409, {
            code: "resume_not_ready_for_delivery_settle",
          }),
        )
        .mockResolvedValue({ ok: true, acked: true });

      await triggerCardAction({
        operator: { open_id: "ou_alice", name: "Alice" },
        context: { open_message_id: "om_card_1", open_chat_id: "oc_dm_real_1" },
        action: { value: { action_id: "dlt:apv:nonce_409_settle:approve" } },
      });

      await vi.waitFor(() => {
        expect(lark.patchedMessages).toHaveLength(1);
      });
      expect(lark.patchedMessages[0]!.content).toContain("处理失败，请到网页处理");
      expect(lark.patchedMessages[0]!.content).not.toContain("已批准");
      expect(lark.patchedMessages[0]!.content).not.toContain("已由");
      expect(backend.ackInterruptResume).toHaveBeenCalledWith(
        expect.objectContaining({
          claim_id: "claim-409-1",
          outcome: "terminal_failed",
        }),
      );
    } finally {
      await app.stop();
    }
  });

  it("when origin-channel executeDelivery returns failed (e.g. 503), does NOT settle_delivery and patches failed card", async () => {
    const { app, backend, feishuAdapter, lark, registeredHandlers } =
      createRealFeishuApp();
    await feishuAdapter.start();
    try {
      const triggerCardAction = registeredHandlers["card.action.trigger"]!;

      vi.mocked(backend.mintActionToken).mockResolvedValueOnce({
        ok: true,
        interactive_enabled: true,
        effective_tier: "L1",
        risk_tier: "L1",
        action_type: "create_workspace",
        token_role: "direct",
        token_hash: "hash_deliv_fail",
        approval_nonce: "nonce_deliv_fail",
        token: "nonce_deliv_fail",
        card_chat_type: "dm",
        card_delivery_address: "feishu:user:ou_alice",
        p2p_chat_id: "oc_dm_real_1",
      });
      vi.mocked(backend.appendThreadMessages)
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeSseEvents([
            {
              event: "metadata",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: RUN_ID,
                turn_index: 1,
              }),
            },
            {
              event: "interrupt",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: RUN_ID,
                interrupt_id: "int_df_1",
                kind: "hitl_confirm",
                action_requests: [{ type: "create_workspace" }],
              }),
            },
          ]),
        })
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeCompletedTurnSseEvents({
            content: "Final text whose delivery fails with 503.",
          }),
        });

      await app.orchestrator.handleInboundEvent(
        makeDmEvent("feishu", "m_df_1", "新建工作区"),
      );

      // Delivery authorization returns 503 -> executeDelivery returns status="failed"
      vi.mocked(backend.authorizeAndClaimDelivery).mockRejectedValueOnce(
        new BackendHttpError("Service Unavailable", 503, { code: "unavailable" }),
      );
      vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
        ok: true,
        idempotent_replay: false,
        outcome: "claimed",
        can_patch_terminal: false,
        patch_ack_mode: null,
        claim_id: "claim-df-1",
        request_key: "55555555-5555-5555-8555-555555555555",
        thread_id: THREAD_ID,
        run_id: RUN_ID,
        interrupt_id: "int_df_1",
        resume_payload: {
          hitl_response: { int_df_1: { decisions: [{ type: "approve" }] } },
        },
        token_hash: "hash_deliv_fail",
      });

      await triggerCardAction({
        operator: { open_id: "ou_alice", name: "Alice" },
        context: { open_message_id: "om_card_1", open_chat_id: "oc_dm_real_1" },
        action: { value: { action_id: "dlt:apv:nonce_deliv_fail:approve" } },
      });

      await vi.waitFor(() => {
        expect(lark.patchedMessages).toHaveLength(1);
      });
      expect(lark.patchedMessages[0]!.content).toContain("处理失败，请到网页处理");
      expect(lark.patchedMessages[0]!.content).not.toContain("已批准");
      expect(lark.patchedMessages[0]!.content).not.toContain("已由");
      const ackCalls = vi
        .mocked(backend.ackInterruptResume)
        .mock.calls.map((c) => c[0]);
      expect(ackCalls.some((c) => c.settle_delivery === true)).toBe(false);
      expect(ackCalls).toContainEqual(
        expect.objectContaining({
          claim_id: "claim-df-1",
          outcome: "terminal_failed",
        }),
      );
    } finally {
      await app.stop();
    }
  });

  it("when resumed turn hits a second interrupt whose delivery fails, does NOT settle_delivery and patches failed card", async () => {
    const { app, backend, feishuAdapter, lark, registeredHandlers } =
      createRealFeishuApp();
    await feishuAdapter.start();
    try {
      const triggerCardAction = registeredHandlers["card.action.trigger"]!;

      // Initial L1 card
      vi.mocked(backend.mintActionToken)
        .mockResolvedValueOnce({
          ok: true,
          interactive_enabled: true,
          effective_tier: "L1",
          risk_tier: "L1",
          action_type: "create_workspace",
          action_labels: { zh: "新建工作区", en: "Create Workspace" },
          token_role: "direct",
          token_hash: "hash_next_int",
          approval_nonce: "nonce_next_int",
          token: "nonce_next_int",
          card_chat_type: "dm",
          card_delivery_address: "feishu:user:ou_alice",
          p2p_chat_id: "oc_dm_real_1",
        })
        // Second interrupt during resume falls back to L3 web link
        .mockResolvedValueOnce({
          ok: true,
          interactive_enabled: true,
          effective_tier: "L3",
          risk_tier: "L3",
          action_type: "delete_workspace",
          reason: "not_in_allowlist",
          token: null,
        });

      vi.mocked(backend.appendThreadMessages)
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeSseEvents([
            {
              event: "metadata",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: RUN_ID,
                turn_index: 1,
              }),
            },
            {
              event: "interrupt",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: RUN_ID,
                interrupt_id: "int_chain_1",
                kind: "hitl_confirm",
                action_requests: [{ type: "create_workspace" }],
              }),
            },
          ]),
        })
        // Resumed stream emits a SECOND interrupt + run_end(interrupted) with no final text
        .mockResolvedValueOnce({
          status: 200,
          isSse: true,
          events: makeSseEvents([
            {
              event: "metadata",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: "run_chain_2",
                turn_index: 1,
              }),
            },
            {
              event: "interrupt",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: "run_chain_2",
                interrupt_id: "int_chain_2",
                kind: "hitl_confirm",
                action_requests: [{ type: "delete_workspace" }],
              }),
            },
            {
              event: "run_end",
              data: JSON.stringify({
                thread_id: THREAD_ID,
                run_id: "run_chain_2",
                outcome: "interrupted",
              }),
            },
          ]),
        });

      await app.orchestrator.handleInboundEvent(
        makeDmEvent("feishu", "m_chain_1", "新建工作区"),
      );

      // Delivery of the second interrupt's web-link prompt fails with 503 -> handleInterruptEvent returns false!
      vi.mocked(backend.authorizeAndClaimDelivery).mockRejectedValueOnce(
        new BackendHttpError("Service Unavailable", 503, { code: "unavailable" }),
      );
      vi.mocked(backend.consumeActionToken).mockResolvedValueOnce({
        ok: true,
        idempotent_replay: false,
        outcome: "claimed",
        can_patch_terminal: false,
        patch_ack_mode: null,
        claim_id: "claim-chain-1",
        request_key: "66666666-6666-5666-8666-666666666666",
        thread_id: THREAD_ID,
        run_id: RUN_ID,
        interrupt_id: "int_chain_1",
        resume_payload: {
          hitl_response: { int_chain_1: { decisions: [{ type: "approve" }] } },
        },
        token_hash: "hash_next_int",
      });

      await triggerCardAction({
        operator: { open_id: "ou_alice", name: "Alice" },
        context: { open_message_id: "om_card_1", open_chat_id: "oc_dm_real_1" },
        action: { value: { action_id: "dlt:apv:nonce_next_int:approve" } },
      });

      await vi.waitFor(() => {
        expect(lark.patchedMessages).toHaveLength(1);
      });
      expect(lark.patchedMessages[0]!.content).toContain("处理失败，请到网页处理");
      expect(lark.patchedMessages[0]!.content).not.toContain("已批准");
      expect(lark.patchedMessages[0]!.content).not.toContain("已由");
      const ackCalls = vi
        .mocked(backend.ackInterruptResume)
        .mock.calls.map((c) => c[0]);
      expect(ackCalls.some((c) => c.settle_delivery === true)).toBe(false);
      expect(ackCalls).toContainEqual(
        expect.objectContaining({
          claim_id: "claim-chain-1",
          outcome: "terminal_failed",
          error: "resume_next_interrupt_delivery_failed",
        }),
      );
    } finally {
      await app.stop();
    }
  });

  it("buildApprovalReconcileMeta parses oc_ p2p_chat_id and client_msg_uuid once and sendApprovalCard reuses reconcileMeta", async () => {
    const { feishuAdapter, lark } = createRealFeishuApp({ chatIdOnSend: null });
    const meta = feishuAdapter.buildApprovalReconcileMeta({
      cardChatType: "dm",
      cardDeliveryAddress: "feishu:user:ou_alice",
      mintData: {
        p2p_chat_id: "  oc_single_parse_1  ",
        client_msg_uuid: "  uuid-single-parse-1  ",
      },
    });
    expect(meta).toEqual({
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
      target_channel_id: "oc_single_parse_1",
      client_msg_uuid: "uuid-single-parse-1",
    });

    // Rejects non-oc_ open_id in the same parser
    const badMeta = feishuAdapter.buildApprovalReconcileMeta({
      cardChatType: "dm",
      cardDeliveryAddress: "feishu:user:ou_alice",
      mintData: { p2p_chat_id: "ou_not_a_chat_id", client_msg_uuid: "   " },
    });
    expect(badMeta).toEqual({
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
    });

    // sendApprovalCard reuses reconcileMeta directly without re-parsing mintData
    const res = await feishuAdapter.sendApprovalCard({
      targetAddress: "feishu:user:ou_alice",
      recipientPlatformUserId: "ou_alice",
      actionLabel: "确认操作",
      token: "nonce_reconcile_1",
      riskTier: "L1",
      webUrl: `https://app.ginlix.ai/chat/t/${THREAD_ID}`,
      reconcileMeta: meta,
    });
    expect(res.channelId).toBe("oc_single_parse_1");
    expect(lark.createdMessages[0]?.uuid).toBe("uuid-single-parse-1");
  });
});

describe("HttpBackendClient action-token & resume-claim wire contract", () => {
  it("calls exact internal routes with X-Service-Token / X-Gateway-Epoch and forwards X-Channel-Resume-Claim-Id on /messages", async () => {
    const calls: Array<{
      url: string;
      method: string;
      headers: Record<string, string>;
      body: unknown;
    }> = [];

    const fakeFetch: typeof fetch = vi.fn(async (input, init) => {
      const url = typeof input === "string" ? input : input.toString();
      const rawHeaders = init?.headers;
      const headers: Record<string, string> = {};
      if (rawHeaders instanceof Headers) {
        rawHeaders.forEach((v, k) => {
          headers[k] = v;
        });
      } else if (rawHeaders && !Array.isArray(rawHeaders)) {
        Object.assign(headers, rawHeaders);
      }
      calls.push({
        url,
        method: init?.method ?? "GET",
        headers,
        body: init?.body ? JSON.parse(String(init.body)) : null,
      });
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const client = new HttpBackendClient({
      baseUrl: "http://127.0.0.1:8000",
      serviceToken: TEST_SERVICE_TOKEN,
      fetchFn: fakeFetch,
    });
    client.setGatewayEpoch(7);

    await client.mintActionToken({
      platform: "feishu",
      dalton_user_id: USER_ID,
      initiator_platform_user_id: "ou_alice",
      origin_chat_type: "dm",
      origin_chat_address: "feishu:@me",
      origin_scope_key: "dm:ou_alice",
      session_generation: 1,
      thread_id: THREAD_ID,
      run_id: RUN_ID,
      interrupt_id: "int_1",
      interrupt_value: { kind: "hitl_confirm", action_requests: [] },
    });
    await client.bindActionTokenCard({
      approval_nonce: "nonce_1",
      phase: "confirm_bound",
      platform: "feishu",
      card_channel_id: "oc_dm_real_1",
      card_message_id: "om_1",
    });
    await client.consumeActionToken({
      approval_nonce: "nonce_1",
      decision: "approve",
      clicker_platform_user_id: "ou_alice",
      platform: "feishu",
      message_id: "om_1",
    });
    await client.ackInterruptResume({
      late_card_results: [{ token_hash: "h1", patch_status: "patched" }],
    });
    await client.appendThreadMessages(
      USER_ID,
      THREAD_ID,
      {
        messages: [],
        platform: "feishu",
        request_key: "req-resume-1",
        hitl_response: { int_1: { decisions: [{ type: "approve" }] } },
      },
      { headers: { "X-Channel-Resume-Claim-Id": "claim-wire-1" } },
    );

    expect(calls.map((c) => c.url)).toEqual([
      "http://127.0.0.1:8000/api/v1/dalton/channels/internal/action-tokens/mint",
      "http://127.0.0.1:8000/api/v1/dalton/channels/internal/action-tokens/bind-card",
      "http://127.0.0.1:8000/api/v1/dalton/channels/internal/action-tokens/consume",
      "http://127.0.0.1:8000/api/v1/dalton/channels/internal/interrupt-resumes/ack",
      `http://127.0.0.1:8000/api/v1/threads/${THREAD_ID}/messages`,
    ]);
    for (const c of calls.slice(0, 4)) {
      expect(c.method).toBe("POST");
      expect(c.headers["X-Service-Token"]).toBe(TEST_SERVICE_TOKEN);
      expect(c.headers["X-Gateway-Epoch"]).toBe("7");
    }
    expect(calls[0]!.headers["X-User-Id"]).toBe(USER_ID);
    expect(calls[4]!.headers["X-Channel-Resume-Claim-Id"]).toBe("claim-wire-1");
    expect(calls[4]!.headers["X-Service-Token"]).toBe(TEST_SERVICE_TOKEN);
    expect(calls[4]!.headers["X-User-Id"]).toBe(USER_ID);
  });
});
