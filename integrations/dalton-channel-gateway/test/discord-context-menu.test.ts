import { describe, expect, it, vi } from "vitest";
import type { BackendClient, SseEvent } from "../src/backend-client.js";
import {
  buildDiscordContextMenuModalPayload,
  DISCORD_COMPONENT_TYPE_ACTION_ROW,
  DISCORD_COMPONENT_TYPE_LABEL,
  DISCORD_COMPONENT_TYPE_STRING_SELECT,
  DISCORD_COMPONENT_TYPE_TEXT_INPUT,
  DiscordChannelAdapter,
  DiscordInteractionHttpClient,
  parseDiscordInteractionCreate,
  RequestClient,
  sendMessageDiscord,
  verifyAndFetchDiscordContextMenuSource,
} from "../src/channels/discord/index.js";
import { DISCORD_PERM } from "../src/channels/discord/permissions.js";
import { DeliveryService } from "../src/delivery-service.js";
import {
  buildDiscordContextMenuCommandName,
  DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
  DISCORD_APPLICATION_COMMAND_TYPE_MESSAGE,
  resolveNativeCommandBrandName,
  runNativeCommandsCli,
  syncDiscordNativeCommands,
} from "../src/native-commands/cli.js";
import { ChannelGatewayOrchestrator } from "../src/orchestrator.js";
import type { AgentRoutesHandler } from "../src/agent-routes.js";

const APP_ID = "123456789012345678";
const BOT_USER_ID = "999999999999999999";
const GUILD_ID = "111111111111111111";
const TEXT_CH_ID = "222222222222222222";
const PRIVATE_THREAD_ID = "333333333333333333";
const CLICKER_ID = "444444444444444444";
const TARGET_MSG_ID = "555555555555555555";
const ROLE_ANALYST = "666666666666666666";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: status === 204 ? {} : { "content-type": "application/json" },
  });
}

function makeWriter() {
  const chunks: string[] = [];
  return {
    write(chunk: string) {
      chunks.push(chunk);
    },
    text() {
      return chunks.join("");
    },
  };
}

describe("Discord message context menu: native-commands composite key & --revoke-context-menu", () => {
  it("resolves BRAND_NAME / DALTON_PROFILE=core and truncates context menu name to 32 UTF-16 code units", () => {
    expect(resolveNativeCommandBrandName({})).toBe("Everflow");
    expect(resolveNativeCommandBrandName({ DALTON_PROFILE: "core" })).toBe("Dalton");
    expect(resolveNativeCommandBrandName({ APP_ENV: "core" })).toBe("Dalton");
    expect(resolveNativeCommandBrandName({ DALTON_PROFILE: "", APP_ENV: "core" })).toBe("Dalton");
    expect(
      resolveNativeCommandBrandName({ DALTON_PROFILE: "core", BRAND_NAME: "AcmeResearch" }),
    ).toBe("AcmeResearch");

    expect(buildDiscordContextMenuCommandName("Everflow")).toBe("转入 Everflow 研判");
    expect(buildDiscordContextMenuCommandName("Dalton")).toBe("转入 Dalton 研判");
    const longName = buildDiscordContextMenuCommandName(
      "SuperLongFinancialResearchPlatformName2026",
    );
    expect(longName.length).toBeLessThanOrEqual(32);
    expect(longName.startsWith("转入 SuperLong")).toBe(true);
  });

  it("syncs (name, commandType) idempotently and --revoke-context-menu deletes only type=3 while preserving CHAT_INPUT", async () => {
    const store: Array<Record<string, unknown>> = [
      {
        id: "cmd_main_chat",
        type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
        name: "main",
        description: "返回 Chief of Staff",
        integration_types: [0],
        contexts: [0, 1],
      },
      {
        id: "cmd_ws_chat",
        type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
        name: "workspace",
        description: "查看可访问的工作区",
        integration_types: [0],
        contexts: [0, 1],
        options: [
          {
            name: "workspace",
            description: "要切换的工作区名称，留空查看可访问列表",
            type: 3,
            required: false,
            autocomplete: true,
          },
        ],
      },
      {
        id: "cmd_new_chat",
        type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
        name: "new",
        description: "在当前工作区新建会话",
        integration_types: [0],
        contexts: [0, 1],
      },
      {
        id: "cmd_stop_chat",
        type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
        name: "stop",
        description: "停止当前任务",
        integration_types: [0],
        contexts: [0, 1],
      },
      // Unrelated user context command (type = 2) with same name as slash command
      {
        id: "cmd_main_user",
        type: 2,
        name: "main",
      },
    ];
    const recorded: Array<{ method: string; path: string; body?: unknown }> = [];
    const fetchImpl: typeof fetch = async (input, init) => {
      const url = new URL(String(input));
      const method = (init?.method ?? "GET").toUpperCase();
      const body =
        typeof init?.body === "string" && init.body.length > 0
          ? JSON.parse(init.body)
          : undefined;
      recorded.push({ method, path: url.pathname, body });

      if (url.pathname === "/api/v10/oauth2/applications/@me") {
        return jsonResponse({ id: APP_ID, name: "DaltonBot" });
      }
      const base = `/api/v10/applications/${APP_ID}/commands`;
      if (method === "GET" && url.pathname === base) {
        return jsonResponse(store);
      }
      if (method === "POST" && url.pathname === base) {
        const created = { id: `cmd_created_${store.length + 1}`, ...(body as Record<string, unknown>) };
        store.push(created);
        return jsonResponse(created, 201);
      }
      if (method === "DELETE" && url.pathname.startsWith(`${base}/`)) {
        const id = decodeURIComponent(url.pathname.slice(`${base}/`.length));
        const idx = store.findIndex((c) => c.id === id);
        if (idx >= 0) store.splice(idx, 1);
        return jsonResponse(null, 204);
      }
      return jsonResponse({ message: "Not Found" }, 404);
    };

    // 1) Sync creates ONLY the missing type=3 message context command ("转入 Dalton 研判")
    const apply1 = await syncDiscordNativeCommands({
      botToken: "test_token_value",
      applicationId: APP_ID,
      brandName: "Dalton",
      mode: "apply",
      fetchImpl,
    });
    expect(apply1.ok).toBe(true);
    expect(apply1.outcomes?.map((o) => [o.name, o.commandType, o.status])).toEqual([
      ["main", 1, "unchanged"],
      ["workspace", 1, "unchanged"],
      ["new", 1, "unchanged"],
      ["stop", 1, "unchanged"],
      ["转入 Dalton 研判", 3, "created"],
    ]);
    const postReq = recorded.find((r) => r.method === "POST");
    expect(postReq?.body).toEqual({
      name: "转入 Dalton 研判",
      type: DISCORD_APPLICATION_COMMAND_TYPE_MESSAGE,
      integration_types: [0],
      contexts: [0, 1],
    });

    // 2) Re-running sync is idempotent (0 writes)
    recorded.length = 0;
    const apply2 = await syncDiscordNativeCommands({
      botToken: "test_token_value",
      applicationId: APP_ID,
      brandName: "Dalton",
      mode: "apply",
      fetchImpl,
    });
    expect(apply2.ok).toBe(true);
    expect(apply2.outcomes?.every((o) => o.status === "unchanged")).toBe(true);
    expect(recorded.filter((r) => r.method !== "GET")).toHaveLength(0);

    // 3) CLI `--revoke-context-menu --apply` deletes ONLY type=3 and keeps all CHAT_INPUT + type=2 commands
    recorded.length = 0;
    const stdout = makeWriter();
    const stderr = makeWriter();
    const exitCode = await runNativeCommandsCli(
      ["--platform", "discord", "--revoke-context-menu", "--apply", "--json"],
      {
        env: {
          DALTON_DISCORD_BOT_TOKEN: "test_token_value",
          DALTON_DISCORD_APPLICATION_ID: APP_ID,
          DALTON_PROFILE: "core",
        },
        stdout,
        stderr,
        fetchImpl,
      },
    );
    expect(exitCode).toBe(0);
    const parsed = JSON.parse(stdout.text()) as {
      ok: boolean;
      outcomes: Array<{ name: string; commandType: number; status: string }>;
      preservedCommands: Array<{ name: string; commandType: number }>;
    };
    expect(parsed.ok).toBe(true);
    expect(parsed.outcomes).toEqual([
      expect.objectContaining({
        name: "转入 Dalton 研判",
        commandType: 3,
        status: "deleted",
      }),
    ]);
    expect(recorded.filter((r) => r.method === "DELETE")).toHaveLength(1);
    expect(store.map((c) => [c.name, c.type])).toEqual([
      ["main", 1],
      ["workspace", 1],
      ["new", 1],
      ["stop", 1],
      ["main", 2],
    ]);
  });
});

describe("Discord message context menu: Modal payload, parsing, and verifyAndFetchDiscordContextMenuSource", () => {
  it("builds Modal with Label (type=18) wrapping StringSelect (type=3) defaulting to dm, and parses data.type=3 & MODAL_SUBMIT", async () => {
    const modalWithPublic = buildDiscordContextMenuModalPayload({
      draftNonce: "nonce_abc123",
      brandName: "Everflow",
      allowPublicThread: true,
    });
    expect(modalWithPublic.custom_id).toBe("dlt:ctx:nonce_abc123");
    expect(modalWithPublic.title).toBe("转入 Everflow 研判");
    expect(modalWithPublic.components).toHaveLength(2);
    expect(modalWithPublic.components[0]?.type).toBe(DISCORD_COMPONENT_TYPE_ACTION_ROW);
    const labelComp = modalWithPublic.components[1] as Record<string, unknown>;
    expect(labelComp.type).toBe(DISCORD_COMPONENT_TYPE_LABEL);
    const selectComp = labelComp.component as {
      type: number;
      custom_id: string;
      options: Array<{ label: string; value: string; default?: boolean }>;
    };
    expect(selectComp.type).toBe(DISCORD_COMPONENT_TYPE_STRING_SELECT);
    expect(selectComp.custom_id).toBe("delivery_mode");
    expect(selectComp.options[0]).toMatchObject({
      label: "发到我的机器人私聊",
      value: "dm",
      default: true,
    });
    expect(selectComp.options[1]).toMatchObject({
      value: "public_thread",
      default: false,
    });

    const modalDmOnly = buildDiscordContextMenuModalPayload({
      draftNonce: "nonce_dm_only",
      brandName: "Dalton",
      allowPublicThread: false,
    });
    expect(modalDmOnly.components).toHaveLength(1);

    // Parse data.type = 3 (MESSAGE context menu)
    const parsedCtx = await parseDiscordInteractionCreate(
      {
        id: "inter_ctx_1",
        application_id: APP_ID,
        type: 2,
        token: "tok_ctx_1",
        guild_id: GUILD_ID,
        channel_id: TEXT_CH_ID,
        channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID, name: "research" },
        member: { user: { id: CLICKER_ID, username: "alice" } },
        data: {
          id: "cmd_ctx",
          name: "转入 Everflow 研判",
          type: 3,
          target_id: TARGET_MSG_ID,
        },
      },
      { verifiedApplicationId: APP_ID, botUserId: BOT_USER_ID },
    );
    expect(parsedCtx.ok).toBe(true);
    if (parsedCtx.ok && parsedCtx.interaction.kind === "message_context_command") {
      expect(parsedCtx.interaction.targetMessageId).toBe(TARGET_MSG_ID);
      expect(parsedCtx.interaction.channelType).toBe(0);
    } else {
      throw new Error("Expected message_context_command");
    }

    // Parse type = 5 (MODAL_SUBMIT) carrying ActionRow TextInput + Label StringSelect
    const parsedModal = await parseDiscordInteractionCreate(
      {
        id: "inter_modal_1",
        application_id: APP_ID,
        type: 5,
        token: "tok_modal_1",
        guild_id: GUILD_ID,
        channel_id: TEXT_CH_ID,
        channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID },
        member: { user: { id: CLICKER_ID, username: "alice" } },
        data: {
          custom_id: "dlt:ctx:nonce_abc123",
          components: [
            {
              type: DISCORD_COMPONENT_TYPE_ACTION_ROW,
              components: [
                {
                  type: DISCORD_COMPONENT_TYPE_TEXT_INPUT,
                  custom_id: "question",
                  value: "重点分析指引变化",
                },
              ],
            },
            {
              type: DISCORD_COMPONENT_TYPE_LABEL,
              component: {
                type: DISCORD_COMPONENT_TYPE_STRING_SELECT,
                custom_id: "delivery_mode",
                values: ["public_thread"],
              },
            },
          ],
        },
      },
      { verifiedApplicationId: APP_ID, botUserId: BOT_USER_ID },
    );
    expect(parsedModal.ok).toBe(true);
    if (parsedModal.ok && parsedModal.interaction.kind === "modal_submit") {
      expect(parsedModal.interaction.draftNonce).toBe("nonce_abc123");
      expect(parsedModal.interaction.question).toBe("重点分析指引变化");
      expect(parsedModal.interaction.deliveryMode).toBe("public_thread");
    } else {
      throw new Error("Expected modal_submit");
    }
  });

  it("enforces live BigInt permissions: channel role deny, removed private-thread member, bot missing READ_MESSAGE_HISTORY, and deleted source message", async () => {
    const fullBits = (
      DISCORD_PERM.VIEW_CHANNEL |
      DISCORD_PERM.READ_MESSAGE_HISTORY |
      DISCORD_PERM.SEND_MESSAGES |
      DISCORD_PERM.CREATE_PUBLIC_THREADS |
      DISCORD_PERM.SEND_MESSAGES_IN_THREADS
    ).toString();

    const makeRest = (opts: {
      channelOverwrites?: Array<{ id: string; type: number; allow: string; deny: string }>;
      botPerms?: string;
      privateThreadMemberStatus?: number;
      sourceMessageStatus?: number;
      sourceIsPrivateThread?: boolean;
      clickerCommunicationDisabledUntil?: string | null;
    }) =>
      new RequestClient("test-bot-token", {
        fetchImpl: async (rawUrl) => {
          const path = new URL(rawUrl).pathname;
          if (path === `/api/v10/guilds/${GUILD_ID}`) {
            return jsonResponse({
              id: GUILD_ID,
              owner_id: "owner_1",
              roles: [
                { id: GUILD_ID, permissions: "0" },
                { id: ROLE_ANALYST, permissions: fullBits },
                { id: "role_bot", permissions: opts.botPerms ?? fullBits },
              ],
            });
          }
          if (path === `/api/v10/guilds/${GUILD_ID}/members/${CLICKER_ID}`) {
            return jsonResponse({
              roles: [ROLE_ANALYST],
              ...(opts.clickerCommunicationDisabledUntil !== undefined
                ? { communication_disabled_until: opts.clickerCommunicationDisabledUntil }
                : {}),
            });
          }
          if (path === `/api/v10/guilds/${GUILD_ID}/members/${BOT_USER_ID}`) {
            return jsonResponse({ roles: ["role_bot"] });
          }
          if (path === `/api/v10/channels/${TEXT_CH_ID}`) {
            return jsonResponse({
              id: TEXT_CH_ID,
              type: 0,
              guild_id: GUILD_ID,
              permission_overwrites: opts.channelOverwrites ?? [],
            });
          }
          if (path === `/api/v10/channels/${PRIVATE_THREAD_ID}`) {
            return jsonResponse({
              id: PRIVATE_THREAD_ID,
              type: 12,
              guild_id: GUILD_ID,
              parent_id: TEXT_CH_ID,
            });
          }
          if (path === `/api/v10/channels/${PRIVATE_THREAD_ID}/thread-members/${CLICKER_ID}`) {
            const st = opts.privateThreadMemberStatus ?? 200;
            return st === 200
              ? jsonResponse({ id: PRIVATE_THREAD_ID, user_id: CLICKER_ID })
              : jsonResponse({ code: 10007, message: "Unknown Member" }, st);
          }
          if (
            path === `/api/v10/channels/${TEXT_CH_ID}/messages/${TARGET_MSG_ID}` ||
            path === `/api/v10/channels/${PRIVATE_THREAD_ID}/messages/${TARGET_MSG_ID}`
          ) {
            const st = opts.sourceMessageStatus ?? 200;
            return st === 200
              ? jsonResponse({
                  id: TARGET_MSG_ID,
                  channel_id: opts.sourceIsPrivateThread ? PRIVATE_THREAD_ID : TEXT_CH_ID,
                  content: "NVDA Q4 guidance beat expectations",
                  author: { id: "author_1", global_name: "Bob" },
                  attachments: [],
                })
              : jsonResponse({ code: 10008, message: "Unknown Message" }, st);
          }
          return jsonResponse({ message: "Not Found" }, 404);
        },
      });

    // 1) Guild role allows, channel role overwrite denies READ_MESSAGE_HISTORY -> rejected
    const denyRes = await verifyAndFetchDiscordContextMenuSource(
      makeRest({
        channelOverwrites: [
          {
            id: ROLE_ANALYST,
            type: 0,
            allow: "0",
            deny: DISCORD_PERM.READ_MESSAGE_HISTORY.toString(),
          },
        ],
      }),
      {
        clickerPlatformUserId: CLICKER_ID,
        botUserId: BOT_USER_ID,
        sourceChatType: "group",
        sourceGuildId: GUILD_ID,
        sourceChannelId: TEXT_CH_ID,
        targetMessageId: TARGET_MSG_ID,
        deliveryMode: "dm",
      },
    );
    expect(denyRes).toEqual({
      ok: false,
      reason: "clicker_missing_source_read_permissions",
      retryable: false,
    });

    // 2) Private thread member removed (404 on thread-members) -> rejected
    const removedRes = await verifyAndFetchDiscordContextMenuSource(
      makeRest({
        sourceIsPrivateThread: true,
        privateThreadMemberStatus: 404,
      }),
      {
        clickerPlatformUserId: CLICKER_ID,
        botUserId: BOT_USER_ID,
        sourceChatType: "group",
        sourceGuildId: GUILD_ID,
        sourceChannelId: PRIVATE_THREAD_ID,
        targetMessageId: TARGET_MSG_ID,
        deliveryMode: "dm",
      },
    );
    expect(removedRes.ok).toBe(false);
    if (!removedRes.ok) {
      expect(removedRes.retryable).toBe(false);
    }

    // 3) Bot missing READ_MESSAGE_HISTORY -> rejected
    const botNoHist = await verifyAndFetchDiscordContextMenuSource(
      makeRest({
        botPerms: DISCORD_PERM.VIEW_CHANNEL.toString(),
      }),
      {
        clickerPlatformUserId: CLICKER_ID,
        botUserId: BOT_USER_ID,
        sourceChatType: "group",
        sourceGuildId: GUILD_ID,
        sourceChannelId: TEXT_CH_ID,
        targetMessageId: TARGET_MSG_ID,
        deliveryMode: "dm",
      },
    );
    expect(botNoHist).toEqual({
      ok: false,
      reason: "bot_missing_source_read_permissions",
      retryable: false,
    });

    // 4) Source message deleted (404 / 10008) -> rejected
    const deletedRes = await verifyAndFetchDiscordContextMenuSource(
      makeRest({ sourceMessageStatus: 404 }),
      {
        clickerPlatformUserId: CLICKER_ID,
        botUserId: BOT_USER_ID,
        sourceChatType: "group",
        sourceGuildId: GUILD_ID,
        sourceChannelId: TEXT_CH_ID,
        targetMessageId: TARGET_MSG_ID,
        deliveryMode: "public_thread",
        destChannelId: TEXT_CH_ID,
        lockedChatAddress: `discord:${GUILD_ID}/${TEXT_CH_ID}`,
      },
    );
    expect(deletedRes.ok).toBe(false);
    if (!deletedRes.ok) {
      expect(deletedRes.retryable).toBe(false);
    }

    // 5) Timed-out clicker cannot post public_thread, but can still read history for dm
    const futureTimeout = new Date(Date.now() + 10 * 60_000).toISOString();
    const timedOutPublicRes = await verifyAndFetchDiscordContextMenuSource(
      makeRest({ clickerCommunicationDisabledUntil: futureTimeout }),
      {
        clickerPlatformUserId: CLICKER_ID,
        botUserId: BOT_USER_ID,
        sourceChatType: "group",
        sourceGuildId: GUILD_ID,
        sourceChannelId: TEXT_CH_ID,
        targetMessageId: TARGET_MSG_ID,
        deliveryMode: "public_thread",
        destChannelId: TEXT_CH_ID,
        lockedChatAddress: `discord:${GUILD_ID}/${TEXT_CH_ID}`,
      },
    );
    expect(timedOutPublicRes).toEqual({
      ok: false,
      reason: "clicker_missing_public_thread_permissions",
      retryable: false,
    });

    const timedOutDmRes = await verifyAndFetchDiscordContextMenuSource(
      makeRest({ clickerCommunicationDisabledUntil: futureTimeout }),
      {
        clickerPlatformUserId: CLICKER_ID,
        botUserId: BOT_USER_ID,
        sourceChatType: "group",
        sourceGuildId: GUILD_ID,
        sourceChannelId: TEXT_CH_ID,
        targetMessageId: TARGET_MSG_ID,
        deliveryMode: "dm",
      },
    );
    expect(timedOutDmRes.ok).toBe(true);

    // 6) Happy path public_thread -> succeeds with re-read text
    const okRes = await verifyAndFetchDiscordContextMenuSource(makeRest({}), {
      clickerPlatformUserId: CLICKER_ID,
      botUserId: BOT_USER_ID,
      sourceChatType: "group",
      sourceGuildId: GUILD_ID,
      sourceChannelId: TEXT_CH_ID,
      targetMessageId: TARGET_MSG_ID,
      deliveryMode: "public_thread",
      destChannelId: TEXT_CH_ID,
      lockedChatAddress: `discord:${GUILD_ID}/${TEXT_CH_ID}`,
    });
    expect(okRes.ok).toBe(true);
    if (okRes.ok) {
      expect(okRes.text).toBe("NVDA Q4 guidance beat expectations");
      expect(okRes.authorName).toBe("Bob");
    }
  });

  it("creates a standalone type=11 public thread (not message-attached) when replyToMessageId is ctx:<hash>", async () => {
    const calls: Array<{ method: string; path: string; body?: unknown }> = [];
    const rest = new RequestClient("test-bot-token", {
      fetchImpl: async (rawUrl, init) => {
        const path = new URL(rawUrl).pathname;
        const method = (init?.method ?? "GET").toUpperCase();
        const body =
          typeof init?.body === "string" && init.body.length > 0
            ? JSON.parse(init.body)
            : undefined;
        calls.push({ method, path, body });

        if (method === "GET" && path === `/api/v10/channels/${TEXT_CH_ID}`) {
          return jsonResponse({ id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID });
        }
        if (method === "GET" && path === `/api/v10/guilds/${GUILD_ID}/threads/active`) {
          return jsonResponse({ threads: [], members: [] });
        }
        if (method === "POST" && path === `/api/v10/channels/${TEXT_CH_ID}/threads`) {
          return jsonResponse({
            id: "thread_standalone_1",
            type: 11,
            guild_id: GUILD_ID,
            parent_id: TEXT_CH_ID,
            owner_id: BOT_USER_ID,
            name: (body as { name: string }).name,
          });
        }
        if (method === "POST" && path === "/api/v10/channels/thread_standalone_1/messages") {
          return jsonResponse({ id: "sent_msg_1", channel_id: "thread_standalone_1" });
        }
        return jsonResponse({ message: "Unexpected" }, 404);
      },
    });

    const sent = await sendMessageDiscord(rest, {
      targetAddress: `discord:${GUILD_ID}/${TEXT_CH_ID}`,
      text: "研判结论：业绩超预期",
      replyToMessageId: "ctx:abcdef0123456789abcdef0123456789",
      newThread: true,
      deliveryKey: "fallback:run_ctx_1",
      botUserId: BOT_USER_ID,
    });

    expect(sent.externalTopicId).toBe("thread_standalone_1");
    expect(calls.some((c) => c.path.includes("/messages/ctx:"))).toBe(false);
    const threadPost = calls.find(
      (c) => c.method === "POST" && c.path === `/api/v10/channels/${TEXT_CH_ID}/threads`,
    );
    expect(threadPost?.body).toMatchObject({ type: 11 });
  });

  it("never falls back to posting in parent channel when ctx: public_thread creation fails with 50013", async () => {
    const calls: Array<{ method: string; path: string; body?: unknown }> = [];
    const rest = new RequestClient("test-bot-token", {
      fetchImpl: async (rawUrl, init) => {
        const path = new URL(rawUrl).pathname;
        const method = (init?.method ?? "GET").toUpperCase();
        const body =
          typeof init?.body === "string" && init.body.length > 0
            ? JSON.parse(init.body)
            : undefined;
        calls.push({ method, path, body });

        if (method === "GET" && path === `/api/v10/channels/${TEXT_CH_ID}`) {
          return jsonResponse({ id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID });
        }
        if (method === "GET" && path === `/api/v10/guilds/${GUILD_ID}/threads/active`) {
          return jsonResponse({ threads: [], members: [] });
        }
        if (method === "POST" && path === `/api/v10/channels/${TEXT_CH_ID}/threads`) {
          return jsonResponse({ code: 50013, message: "Missing Permissions" }, 403);
        }
        return jsonResponse({ message: "Unexpected" }, 404);
      },
    });

    await expect(
      sendMessageDiscord(rest, {
        targetAddress: `discord:${GUILD_ID}/${TEXT_CH_ID}`,
        text: "研判正文绝不能泄漏到父频道",
        replyToMessageId: "ctx:abcdef0123456789abcdef0123456789",
        threadScopeKey: `chat:${GUILD_ID}/${TEXT_CH_ID}:topic:ctx:abcdef0123456789abcdef0123456789`,
        newThread: true,
        deliveryKey: "fallback:run_ctx_50013",
        botUserId: BOT_USER_ID,
      }),
    ).rejects.toMatchObject({
      outcome: "failed",
      code: "not_allowed",
      errorDetail: "discord_code:50013",
    });

    expect(
      calls.some(
        (c) =>
          c.method === "POST" &&
          c.path === `/api/v10/channels/${TEXT_CH_ID}/messages`,
      ),
    ).toBe(false);
  });
});

describe("Discord message context menu: Orchestrator end-to-end (prepare -> Modal -> consume -> verify -> 50007 fallback & I-7 fail)", () => {
  function buildOrchestratorHarness(opts: {
    verifyResult?:
      | { ok: true; message: { id: string; channel_id: string; content: string }; text: string; attachments: []; authorName?: string }
      | { ok: false; reason: string; retryable: boolean };
    dmSend50007?: boolean;
    deliveryMode?: "dm" | "public_thread";
    publicThreadCreate50013?: boolean;
    publicThreadMessageSend50013?: boolean;
    failEphemeralPatch?: boolean;
    omitPrepareBrandName?: boolean;
  }) {
    const callbacks: Array<{ url: string; method: string; body: unknown }> = [];
    const restCalls: Array<{ method: string; path: string; body?: unknown }> = [];
    const interactionClient = new DiscordInteractionHttpClient({
      fetchImpl: async (input, init) => {
        const method = (init?.method ?? "POST").toUpperCase();
        const body =
          typeof init?.body === "string" && init.body.length > 0
            ? JSON.parse(init.body)
            : undefined;
        callbacks.push({
          url: String(input),
          method,
          body,
        });
        if (opts.failEphemeralPatch && method === "PATCH") {
          return jsonResponse({ code: 10015, message: "Unknown Webhook" }, 404);
        }
        return jsonResponse({}, 200);
      },
    });

    const rest = new RequestClient("test-bot-token", {
      fetchImpl: async (rawUrl, init) => {
        const path = new URL(rawUrl).pathname;
        const method = (init?.method ?? "GET").toUpperCase();
        const body =
          typeof init?.body === "string" && init.body.length > 0
            ? JSON.parse(init.body)
            : undefined;
        restCalls.push({ method, path, body });
        if (path === "/api/v10/oauth2/applications/@me") {
          return jsonResponse({ id: APP_ID, name: "DaltonBot" });
        }
        if (path === "/api/v10/users/@me/channels") {
          return jsonResponse({ id: "dm_ch_clicker", type: 1 });
        }
        if (path === "/api/v10/channels/dm_ch_clicker/messages") {
          if (opts.dmSend50007) {
            return jsonResponse(
              { code: 50007, message: "Cannot send messages to this user" },
              403,
            );
          }
          return jsonResponse({ id: "dm_sent_1", channel_id: "dm_ch_clicker" });
        }
        if (method === "GET" && path === `/api/v10/channels/${TEXT_CH_ID}`) {
          return jsonResponse({ id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID });
        }
        if (method === "GET" && path === `/api/v10/guilds/${GUILD_ID}/threads/active`) {
          return jsonResponse({ threads: [], members: [] });
        }
        if (method === "POST" && path === `/api/v10/channels/${TEXT_CH_ID}/threads`) {
          if (opts.publicThreadCreate50013) {
            return jsonResponse({ code: 50013, message: "Missing Permissions" }, 403);
          }
          return jsonResponse({
            id: "thread_pub_1",
            type: 11,
            guild_id: GUILD_ID,
            parent_id: TEXT_CH_ID,
            owner_id: BOT_USER_ID,
            name: (body as { name?: string })?.name ?? "研判",
          });
        }
        if (method === "POST" && path === "/api/v10/channels/thread_pub_1/messages") {
          if (opts.publicThreadMessageSend50013) {
            return jsonResponse({ code: 50013, message: "Missing Permissions" }, 403);
          }
          return jsonResponse({ id: "thread_msg_1", channel_id: "thread_pub_1" });
        }
        return jsonResponse({ message: "Not Found" }, 404);
      },
    });

    const adapter = new DiscordChannelAdapter({
      botToken: "test-bot-token",
      botUserId: BOT_USER_ID,
      applicationId: APP_ID,
      rest,
      interactionHttpClient: interactionClient,
    });
    vi.spyOn(adapter, "isConnected").mockReturnValue(true);
    const verifySpy = vi
      .spyOn(adapter, "verifyAndFetchContextMenuSource")
      .mockResolvedValue(
        opts.verifyResult ?? {
          ok: true,
          message: {
            id: TARGET_MSG_ID,
            channel_id: TEXT_CH_ID,
            content: "原消息正文：Q4 营收同比增长 35%",
          },
          text: "原消息正文：Q4 营收同比增长 35%",
          attachments: [],
          authorName: "Alice",
        },
      );

    const inboundProgressUpdates: Array<Record<string, unknown>> = [];
    const backend = {
      prepareDiscordContextMenuDraft: vi.fn(async () => ({
        ok: true,
        linked: true,
        allowed: true,
        draft_nonce: "draft_nonce_e2e",
        allow_public_thread: true,
        ...(opts.omitPrepareBrandName ? {} : { brand_name: "Everflow" }),
      })),
      consumeDiscordContextMenuDraft: vi.fn(async () => {
        const isPublic = opts.deliveryMode === "public_thread";
        const ctxMsgId = "ctx:11223344556677889900aabbccddeeff";
        return {
          ok: true,
          linked: true,
          allowed: true,
          dalton_user_id: "user_alice",
          user_tier: "internal",
          inbound_message_id: ctxMsgId,
          request_key: "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
          workspace_id: "ws_locked_1",
          external_thread_id: isPublic
            ? `discord:chat:${GUILD_ID}/${TEXT_CH_ID}:topic:${ctxMsgId}:user:user_alice:gen:1`
            : "discord:dm:444:user:user_alice:gen:1",
          generation: 1,
          chat_type: (isPublic ? "group" : "dm") as "group" | "dm",
          chat_address: isPublic
            ? `discord:${GUILD_ID}/${TEXT_CH_ID}`
            : "discord:@me",
          thread_scope_key: isPublic
            ? `chat:${GUILD_ID}/${TEXT_CH_ID}:topic:${ctxMsgId}`
            : `dm:${CLICKER_ID}`,
          delivery_mode: (isPublic ? "public_thread" : "dm") as
            | "public_thread"
            | "dm",
          source_chat_type: "group" as const,
          source_chat_address: `discord:${GUILD_ID}/${TEXT_CH_ID}`,
          source_guild_id: GUILD_ID,
          source_channel_id: TEXT_CH_ID,
          dest_channel_id: isPublic ? TEXT_CH_ID : null,
          target_message_id: TARGET_MSG_ID,
          question: "请评估毛利率风险",
          brand_name: "Everflow",
        };
      }),
      updateInboundProgress: vi.fn(async (req: Record<string, unknown>) => {
        inboundProgressUpdates.push(req);
        return {
          ok: true,
          status: (req.status as string) ?? "pending",
          sent_to_current_count: 0,
        };
      }),
      createThreadMessages: vi.fn(async () => ({
        isSse: true,
        status: 200,
        events: (async function* (): AsyncGenerator<SseEvent, void, unknown> {
          yield {
            event: "turn_start",
            data: JSON.stringify({
              thread_id: "tid_ctx_50007",
              run_id: "rid_ctx_50007",
              turn_index: 1,
            }),
          };
          yield {
            event: "message_chunk",
            data: JSON.stringify({
              content: "毛利率研判结论如下。",
              content_type: "text",
            }),
          };
          yield {
            event: "run_end",
            data: JSON.stringify({
              thread_id: "tid_ctx_50007",
              run_id: "rid_ctx_50007",
              outcome: "success",
              turn_index: 1,
            }),
          };
        })(),
      })),
      getChannelState: vi.fn(async () => ({
        linked: true,
        identities: { discord: { platform_user_id: CLICKER_ID } },
      })),
      authorizeAndClaimDelivery: vi.fn(async (req: Record<string, unknown>) => {
        const reqTarget = typeof req.target === "string" ? req.target : "discord:@me";
        const isDm = reqTarget.toLowerCase() === "discord:@me";
        return {
          claim_status: "claimed",
          delivery_attempt: 1,
          resolved_platform: "discord",
          resolved_target_address: reqTarget,
          dm_recipient_platform_user_id: isDm ? CLICKER_ID : null,
          root_message_id: isDm ? null : "ctx:11223344556677889900aabbccddeeff",
          sent_chunks: 0,
          is_current: true,
        };
      }),
      registerAndResolveInbound: vi.fn(async (req: Record<string, unknown>) => ({
        existing_status: "pending",
        linked: true,
        allowed: true,
        dalton_user_id: "user_alice",
        user_tier: "internal",
        request_key: req.request_key,
        retry_request_key: null,
        resubmitted_request_key: null,
        steered_into_run_id: null,
        thread_id: null,
        run_id: null,
        turn_index: null,
        workspace_id: "ws_locked_1",
        external_thread_id: "discord:dm:444:user:user_alice:gen:1",
        generation: 1,
        fallback_pending: false,
        sent_to_current_count: 0,
        uploaded_attachments: [],
        raw_payload: req.raw_payload ?? {},
        pending_interrupt: null,
      })),
      recoverState: vi.fn(async () => ({
        inbound_events: [
          {
            platform: "discord",
            message_id: "ctx:99887766554433221100ffeeddccbbaa",
            platform_user_id: CLICKER_ID,
            dalton_user_id: "user_alice",
            chat_type: "dm",
            chat_address: "discord:@me",
            thread_scope_key: `dm:${CLICKER_ID}`,
            request_key: "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff",
            retry_request_key: null,
            resubmitted_request_key: null,
            steered_into_run_id: null,
            thread_id: null,
            run_id: null,
            turn_index: null,
            workspace_id: "ws_locked_1",
            external_thread_id: "discord:dm:444:user:user_alice:gen:1",
            generation: 1,
            status: "pending",
            fallback_pending: false,
            sent_to_current_count: 0,
            uploaded_attachments: [],
            raw_payload: {
              kind: "discord_context_menu",
              platform_user_id: CLICKER_ID,
              generation: 1,
              delivery_mode: "dm",
              source_chat_type: "group",
              source_chat_address: `discord:${GUILD_ID}/${TEXT_CH_ID}`,
              source_guild_id: GUILD_ID,
              source_channel_id: TEXT_CH_ID,
              dest_channel_id: null,
              target_message_id: TARGET_MSG_ID,
              question: "重启恢复后继续研判",
            },
            pending_interrupt: null,
          },
        ],
        thread_watches: [],
        background_runs: [],
        automation_runs: [],
        deliveries: [],
      })),
      updateDeliveryProgress: vi.fn(async (req: Record<string, unknown>) => ({
        ok: true,
        ...(typeof req.confirmed_thread_address === "string"
          ? {
              confirmed_thread_address: req.confirmed_thread_address,
              discord_body_phase:
                typeof req.discord_body_phase === "string"
                  ? req.discord_body_phase
                  : "before_body",
            }
          : typeof req.discord_body_phase === "string"
            ? { discord_body_phase: req.discord_body_phase }
            : {}),
      })),
    } as unknown as BackendClient;

    const adapters = new Map([["discord" as const, adapter]]);
    const deliveryService = new DeliveryService({
      backend,
      adapters,
      webBaseUrl: "https://app.everflow.ai",
    });
    const orchestrator = new ChannelGatewayOrchestrator({
      backend,
      adapters,
      deliveryService,
      agentRoutes: {} as AgentRoutesHandler,
      webBaseUrl: "https://app.everflow.ai",
    });

    return { adapter, backend, orchestrator, callbacks, restCalls, verifySpy, inboundProgressUpdates };
  }

  it("opens Modal before defer on data.type=3, then on MODAL_SUBMIT hits DM 50007 and updates ephemeral reply with web deep link", async () => {
    const h = buildOrchestratorHarness({ dmSend50007: true });

    // Step 1: right-click message context command -> calls prepare -> opens Modal (type = 9), NEVER defers first
    await h.adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter_ctx_e2e",
      application_id: APP_ID,
      type: 2,
      token: "tok_ctx_e2e",
      guild_id: GUILD_ID,
      channel_id: TEXT_CH_ID,
      channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: CLICKER_ID, username: "alice" } },
      data: {
        id: "cmd_ctx_1",
        name: "转入 Everflow 研判",
        type: 3,
        target_id: TARGET_MSG_ID,
      },
    });
    expect(h.callbacks).toHaveLength(1);
    expect((h.callbacks[0]!.body as { type: number }).type).toBe(9);

    // Step 2: submit Modal -> defers (type = 5, flags = 64) -> consume -> verify -> run -> DM 50007 -> updates @original with web deep link
    h.callbacks.length = 0;
    await h.adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter_modal_e2e",
      application_id: APP_ID,
      type: 5,
      token: "tok_modal_e2e",
      guild_id: GUILD_ID,
      channel_id: TEXT_CH_ID,
      channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: CLICKER_ID, username: "alice" } },
      data: {
        custom_id: "dlt:ctx:draft_nonce_e2e",
        components: [
          {
            type: DISCORD_COMPONENT_TYPE_ACTION_ROW,
            components: [
              {
                type: DISCORD_COMPONENT_TYPE_TEXT_INPUT,
                custom_id: "question",
                value: "请评估毛利率风险",
              },
            ],
          },
        ],
      },
    });

    expect(h.verifySpy).toHaveBeenCalledTimes(1);
    expect((h.callbacks[0]!.body as { type: number }).type).toBe(5);
    const patchEdits = h.callbacks.filter((c) => c.method === "PATCH");
    expect(
      patchEdits.some((e) => {
        const content = (e.body as { content?: string }).content ?? "";
        return (
          content.includes("50007") &&
          content.includes("https://app.everflow.ai/chat/t/tid_ctx_50007")
        );
      }),
    ).toBe(true);
  });

  it("titles the Modal with the resolved deployment brand when prepare omits brand_name", async () => {
    vi.stubEnv("BRAND_NAME", "");
    vi.stubEnv("DALTON_PROFILE", "");
    vi.stubEnv("APP_ENV", "core");
    try {
      const h = buildOrchestratorHarness({ omitPrepareBrandName: true });
      await h.adapter.handleDispatch("INTERACTION_CREATE", {
        id: "inter_ctx_brand",
        application_id: APP_ID,
        type: 2,
        token: "tok_ctx_brand",
        guild_id: GUILD_ID,
        channel_id: TEXT_CH_ID,
        channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID },
        member: { user: { id: CLICKER_ID, username: "alice" } },
        data: {
          id: "cmd_ctx_1",
          name: "转入 Dalton 研判",
          type: 3,
          target_id: TARGET_MSG_ID,
        },
      });
      expect(h.callbacks).toHaveLength(1);
      const body = h.callbacks[0]!.body as { type: number; data: { title: string } };
      expect(body.type).toBe(9);
      expect(body.data.title).toBe("转入 Dalton 研判");
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("marks ctx: inbound row failed via I-7 and prompts user when source message verification fails", async () => {
    const h = buildOrchestratorHarness({
      verifyResult: {
        ok: false,
        reason: "source_message_not_found",
        retryable: false,
      },
    });

    await h.adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter_modal_fail",
      application_id: APP_ID,
      type: 5,
      token: "tok_modal_fail",
      guild_id: GUILD_ID,
      channel_id: TEXT_CH_ID,
      channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: CLICKER_ID, username: "alice" } },
      data: {
        custom_id: "dlt:ctx:draft_nonce_e2e",
        components: [],
      },
    });

    expect(h.inboundProgressUpdates).toContainEqual(
      expect.objectContaining({
        platform: "discord",
        message_id: "ctx:11223344556677889900aabbccddeeff",
        status: "failed",
        fallback_pending: false,
      }),
    );
    const patchEdits = h.callbacks.filter((c) => c.method === "PATCH");
    expect(
      patchEdits.some((e) =>
        ((e.body as { content?: string }).content ?? "").includes(
          "请确认原消息仍可访问后重新操作",
        ),
      ),
    ).toBe(true);
  });

  it("startup recovery reuses verifyAndFetchContextMenuSource for pending ctx: rows and settles I-7 on failure", async () => {
    const h = buildOrchestratorHarness({
      verifyResult: {
        ok: false,
        reason: "clicker_not_private_thread_member",
        retryable: false,
      },
    });

    await h.orchestrator.startStartupRecoveryInBackground();

    expect(h.verifySpy).toHaveBeenCalledTimes(1);
    expect(h.inboundProgressUpdates).toContainEqual(
      expect.objectContaining({
        platform: "discord",
        message_id: "ctx:99887766554433221100ffeeddccbbaa",
        status: "failed",
        fallback_pending: false,
      }),
    );
  });

  it("settles inbound (fallback_pending=false) without restart re-delivery when public_thread fails and private web link is sent, and distinguishes thread creation vs thread message send failures", async () => {
    // Case 1: thread creation fails (50013) -> active ephemeral responder receives create-failure notice,
    // inbound settles with fallback_pending=false, and restart recovery does not retry public delivery.
    const h1 = buildOrchestratorHarness({
      deliveryMode: "public_thread",
      publicThreadCreate50013: true,
    });
    await h1.adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter_modal_pub_50013",
      application_id: APP_ID,
      type: 5,
      token: "tok_modal_pub_50013",
      guild_id: GUILD_ID,
      channel_id: TEXT_CH_ID,
      channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: CLICKER_ID, username: "alice" } },
      data: {
        custom_id: "dlt:ctx:draft_nonce_e2e",
        components: [
          {
            type: DISCORD_COMPONENT_TYPE_LABEL,
            component: {
              type: DISCORD_COMPONENT_TYPE_STRING_SELECT,
              custom_id: "delivery_mode",
              values: ["public_thread"],
            },
          },
        ],
      },
    });
    expect(
      h1.restCalls.some(
        (c) =>
          c.method === "POST" &&
          c.path === `/api/v10/channels/${TEXT_CH_ID}/messages`,
      ),
    ).toBe(false);
    const finalInboundUpdate1 = h1.inboundProgressUpdates.at(-1);
    expect(finalInboundUpdate1).toMatchObject({
      platform: "discord",
      message_id: "ctx:11223344556677889900aabbccddeeff",
      status: "completed",
      fallback_pending: false,
    });
    const patchEdits = h1.callbacks.filter((c) => c.method === "PATCH");
    expect(
      patchEdits.some((e) => {
        const content = (e.body as { content?: string }).content ?? "";
        return (
          content.includes("无法在该频道新建子区，请到网页查看") &&
          content.includes("https://app.everflow.ai/chat/t/tid_ctx_50007")
        );
      }),
    ).toBe(true);

    // Simulate restart recovery seeing the persisted settled row (completed, fallback_pending=false):
    // must NOT attempt any further delivery to the public channel.
    h1.restCalls.length = 0;
    (h1.backend.authorizeAndClaimDelivery as ReturnType<typeof vi.fn>).mockClear();
    (h1.backend.recoverState as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      inbound_events: [
        {
          platform: "discord",
          message_id: "ctx:11223344556677889900aabbccddeeff",
          platform_user_id: CLICKER_ID,
          dalton_user_id: "user_alice",
          chat_type: "group",
          chat_address: `discord:${GUILD_ID}/${TEXT_CH_ID}`,
          thread_scope_key: `chat:${GUILD_ID}/${TEXT_CH_ID}:topic:ctx:11223344556677889900aabbccddeeff`,
          request_key: "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
          retry_request_key: null,
          resubmitted_request_key: null,
          steered_into_run_id: null,
          thread_id: "tid_ctx_50007",
          run_id: "rid_ctx_50007",
          turn_index: 1,
          workspace_id: "ws_locked_1",
          external_thread_id: `discord:chat:${GUILD_ID}/${TEXT_CH_ID}:topic:ctx:11223344556677889900aabbccddeeff:user:user_alice:gen:1`,
          generation: 1,
          status: finalInboundUpdate1!.status,
          fallback_pending: finalInboundUpdate1!.fallback_pending,
          sent_to_current_count: 0,
          uploaded_attachments: [],
          raw_payload: {
            kind: "discord_context_menu",
            platform_user_id: CLICKER_ID,
            delivery_mode: "public_thread",
          },
          pending_interrupt: null,
        },
      ],
      thread_watches: [],
      background_runs: [],
      automation_runs: [],
      deliveries: [],
    });
    await h1.orchestrator.startStartupRecoveryInBackground();
    expect(h1.backend.authorizeAndClaimDelivery).not.toHaveBeenCalled();
    expect(h1.restCalls).toHaveLength(0);

    // Case 2: ephemeral reply fails -> falls back to clicker DM with web deep link,
    // settles inbound with fallback_pending=false, and never posts to parent channel.
    const h2 = buildOrchestratorHarness({
      deliveryMode: "public_thread",
      publicThreadCreate50013: true,
      failEphemeralPatch: true,
    });
    await h2.adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter_modal_pub_50013_dm",
      application_id: APP_ID,
      type: 5,
      token: "tok_modal_pub_50013_dm",
      guild_id: GUILD_ID,
      channel_id: TEXT_CH_ID,
      channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: CLICKER_ID, username: "alice" } },
      data: {
        custom_id: "dlt:ctx:draft_nonce_e2e",
        components: [],
      },
    });
    expect(
      h2.restCalls.some(
        (c) =>
          c.method === "POST" &&
          c.path === `/api/v10/channels/${TEXT_CH_ID}/messages`,
      ),
    ).toBe(false);
    expect(h2.inboundProgressUpdates.at(-1)).toMatchObject({
      platform: "discord",
      message_id: "ctx:11223344556677889900aabbccddeeff",
      status: "completed",
      fallback_pending: false,
    });
    const dmPosts = h2.restCalls.filter(
      (c) =>
        c.method === "POST" &&
        c.path === "/api/v10/channels/dm_ch_clicker/messages",
    );
    expect(
      dmPosts.some((p) => {
        const content = (p.body as { content?: string })?.content ?? "";
        return (
          content.includes("无法在该频道新建子区，请到网页查看") &&
          content.includes("https://app.everflow.ai/chat/t/tid_ctx_50007")
        );
      }),
    ).toBe(true);

    // Case 3: thread creation succeeds, but posting the body into the new thread fails (50013) ->
    // prompts "无法在新建的子区发送消息，请到网页查看" (NOT "无法在该频道新建子区") and settles inbound.
    const h3 = buildOrchestratorHarness({
      deliveryMode: "public_thread",
      publicThreadMessageSend50013: true,
    });
    await h3.adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter_modal_pub_send_50013",
      application_id: APP_ID,
      type: 5,
      token: "tok_modal_pub_send_50013",
      guild_id: GUILD_ID,
      channel_id: TEXT_CH_ID,
      channel: { id: TEXT_CH_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: CLICKER_ID, username: "alice" } },
      data: {
        custom_id: "dlt:ctx:draft_nonce_e2e",
        components: [],
      },
    });
    expect(
      h3.restCalls.some(
        (c) =>
          c.method === "POST" &&
          c.path === `/api/v10/channels/${TEXT_CH_ID}/threads`,
      ),
    ).toBe(true);
    expect(
      h3.restCalls.some(
        (c) =>
          c.method === "POST" &&
          c.path === "/api/v10/channels/thread_pub_1/messages",
      ),
    ).toBe(true);
    expect(
      h3.restCalls.some(
        (c) =>
          c.method === "POST" &&
          c.path === `/api/v10/channels/${TEXT_CH_ID}/messages`,
      ),
    ).toBe(false);
    expect(h3.inboundProgressUpdates.at(-1)).toMatchObject({
      platform: "discord",
      message_id: "ctx:11223344556677889900aabbccddeeff",
      status: "completed",
      fallback_pending: false,
    });
    const patchEdits3 = h3.callbacks.filter((c) => c.method === "PATCH");
    expect(
      patchEdits3.some((e) => {
        const content = (e.body as { content?: string }).content ?? "";
        return (
          content.includes("无法在新建的子区发送消息，请到网页查看") &&
          content.includes("https://app.everflow.ai/chat/t/tid_ctx_50007") &&
          !content.includes("无法在该频道新建子区")
        );
      }),
    ).toBe(true);
  });
});
