import type * as Lark from "@larksuiteoapi/node-sdk";
import { describe, expect, it, vi } from "vitest";
import { AgentRoutesHandler } from "../src/agent-routes.js";
import type { I3SessionCommandRequest, I3SessionCommandResponse } from "../src/backend-client.js";
import type { ChannelAdapter } from "../src/channels/adapter.js";
import {
  buildDiscordWorkspaceSelectComponents,
  DISCORD_COMPONENT_TYPE_ACTION_ROW,
  DISCORD_COMPONENT_TYPE_STRING_SELECT,
  DISCORD_EPHEMERAL_MESSAGE_FLAG,
  DISCORD_INTERACTION_CALLBACK_TYPE_DEFERRED_UPDATE_MESSAGE,
  DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND,
  DISCORD_INTERACTION_TYPE_MESSAGE_COMPONENT,
  DISCORD_SELECT_MAX_OPTIONS,
  DISCORD_WORKSPACE_SELECT_CUSTOM_ID,
  DISCORD_WORKSPACE_SELECT_HOME_VALUE,
  DiscordChannelAdapter,
  DiscordInteractionHttpClient,
  parseDiscordInteractionCreate,
} from "../src/channels/discord/index.js";
import { FakeChannelAdapter } from "../src/channels/fake-adapter.js";
import {
  FEISHU_BOT_MENU_KEY_COMMANDS,
  FeishuChannelAdapter,
  monitorWebSocket,
  parseFeishuBotMenuEvent,
} from "../src/channels/feishu/monitor.js";
import {
  formatSlashCommandHelp,
  formatWorkspaceSwitchCommand,
  parseSlashCommand,
} from "../src/commands.js";
import { DeliveryService } from "../src/delivery-service.js";
import { syncFeishuNativeCommands } from "../src/native-commands/feishu-registrar.js";
import { FEISHU_BOT_MENU_CHECK_NOTE } from "../src/native-commands/manifest.js";
import { ChannelGatewayOrchestrator } from "../src/orchestrator.js";
import type { ChannelPlatform } from "../src/types.js";
import { createMockBackend, HOME_WS_ID, USER_ID } from "./helpers.js";

const WEB_BASE = "https://dalton.example.com";
const APP_ID = "123456789012345678";
const GUILD_ID = "222222222222222222";
const CHANNEL_ID = "333333333333333333";
const USER_DISCORD_ID = "444444444444444444";
const WS_ALPHA_ID = "11111111-1111-4111-8111-111111111111";
const WS_BETA_ID = "22222222-2222-4222-8222-222222222222";

function createOrchestratorHarness(adapters: Map<ChannelPlatform, ChannelAdapter>) {
  const backend = createMockBackend();
  const deliveryService = new DeliveryService({
    backend,
    adapters,
    webBaseUrl: WEB_BASE,
  });
  const agentRoutes = new AgentRoutesHandler({
    backend,
    deliveryService,
    adapters,
    webBaseUrl: WEB_BASE,
  });
  const orchestrator = new ChannelGatewayOrchestrator({
    backend,
    adapters,
    deliveryService,
    agentRoutes,
    webBaseUrl: WEB_BASE,
  });
  return { backend, deliveryService, orchestrator };
}

describe("Channel Phase 2 Batch 4 Step 1 — /help across all three channels", () => {
  it("parses /help before /<workspace name> shortcut while preserving shortcut switching", () => {
    for (const platform of ["feishu", "discord", "weixin", undefined] as const) {
      expect(parseSlashCommand("/help", "dm", platform)).toEqual({
        kind: "help",
        canonicalCommand: "/help",
      });
      expect(parseSlashCommand("  /HELP  ", "group", platform)).toEqual({
        kind: "help",
        canonicalCommand: "/help",
      });
      expect(parseSlashCommand("/help extra", "dm", platform)).toMatchObject({
        kind: "invalid",
        reason: "unexpected_arguments",
      });
      expect(parseSlashCommand("/A股研究", "dm", platform)).toEqual({
        kind: "session",
        cmd: "workspace_switch",
        targetKind: "shortcut_name",
        workspaceQuery: "A股研究",
        canonicalCommand: "/A股研究",
      });
    }

    const helpText = formatSlashCommandHelp();
    expect(helpText).toContain("/main");
    expect(helpText).toContain("/workspace <名称>");
    expect(helpText).toContain("通用方式");
    expect(helpText).toContain("/<工作区名>");
    expect(helpText).toContain("快捷");
    expect(helpText).toContain("/new");
    expect(helpText).toContain("/stop");
    expect(helpText).toContain("/unbind");
    expect(helpText).toContain("/help");

    // Workspaces colliding with built-in commands must render as `/workspace <name>`
    for (const builtinName of [
      "unbind",
      "UNBIND",
      "stop",
      "help",
      "new",
      "main",
      "bind",
      "workspace",
      "stop loss",
      "bind DLT-1234",
    ]) {
      expect(formatWorkspaceSwitchCommand(builtinName)).toBe(
        `/workspace ${builtinName}`,
      );
    }
    expect(formatWorkspaceSwitchCommand("宏观策略")).toBe("/宏观策略");
    expect(formatWorkspaceSwitchCommand("A股 量化")).toBe("/A股 量化");
  });

  it("delivers /help directly on Feishu and Discord without calling I-3, and via sendWeixinCommandHintViaPreflight on Weixin", async () => {
    const feishu = new FakeChannelAdapter("feishu");
    const discord = new FakeChannelAdapter("discord");
    const weixin = new FakeChannelAdapter("weixin");
    const adapters = new Map<ChannelPlatform, ChannelAdapter>([
      ["feishu", feishu],
      ["discord", discord],
      ["weixin", weixin],
    ]);
    const { backend } = createOrchestratorHarness(adapters);

    await feishu.emitInbound({
      platform: "feishu",
      platformUserId: "ou_help_1",
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: "dm:ou_help_1",
      messageId: "om_help_feishu",
      text: "/help",
      commandText: "/help",
    });

    await discord.emitInbound({
      platform: "discord",
      platformUserId: USER_DISCORD_ID,
      chatType: "dm",
      chatAddress: "discord:@me",
      chatId: "@me",
      threadScopeKey: `dm:${USER_DISCORD_ID}`,
      messageId: "dm_help_discord",
      text: "/help",
      commandText: "/help",
    });

    await weixin.emitInbound({
      platform: "weixin",
      platformUserId: "wx_user_help@im.wechat",
      chatType: "dm",
      chatAddress: "weixin:@me",
      chatId: "",
      threadScopeKey: "dm:wx_user_help@im.wechat",
      messageId: "wx_msg_help_1",
      text: "/help",
      commandText: "/help",
      weixinAccountId: "00000000-0000-4000-8000-000000000001",
      weixinContextToken: "ctx_help_tok_1",
      weixinBotId: "bot_help_1",
      weixinBotGeneration: 1,
      weixinContextSeq: 12,
    });

    expect(backend.sessionCommand).not.toHaveBeenCalled();

    expect(feishu.sentTexts).toHaveLength(1);
    expect(feishu.sentTexts[0]!.text).toBe(formatSlashCommandHelp());
    expect(feishu.sentTexts[0]!.replyToMessageId).toBe("om_help_feishu");

    expect(discord.sentTexts).toHaveLength(1);
    expect(discord.sentTexts[0]!.text).toBe(formatSlashCommandHelp());
    expect(discord.sentTexts[0]!.replyToMessageId).toBe("dm_help_discord");

    expect(backend.registerAndResolveInbound).toHaveBeenCalledWith(
      expect.objectContaining({
        platform: "weixin",
        message_id: "wx_msg_help_1",
        weixin_context_token: "ctx_help_tok_1",
      }),
    );
    expect(weixin.sentTexts).toHaveLength(1);
    expect(weixin.sentTexts[0]!.text).toBe(formatSlashCommandHelp());
    expect(backend.updateInboundProgress).toHaveBeenCalledWith(
      expect.objectContaining({
        platform: "weixin",
        message_id: "wx_msg_help_1",
        status: "completed",
        command_reply_pending: false,
      }),
    );
  });
});

describe("Channel Phase 2 Batch 4 Step 1 — Feishu application.bot.menu_v6 (plain-text workspace list, no card.action.trigger)", () => {
  it("subscribes to application.bot.menu_v6 without card.action.trigger and parses all 4 menu keys", async () => {
    const registeredHandlers: Record<string, (data: unknown) => Promise<void>> = {};
    const receivedEvents: Array<Parameters<Parameters<typeof monitorWebSocket>[0]["onEvent"]>[0]> = [];

    const handle = await monitorWebSocket({
      creds: { appId: "cli_test", appSecret: "sec_test" },
      wsClientFactory: () => ({
        start: async () => undefined,
        close: () => undefined,
      }),
      eventDispatcherFactory: () =>
        ({
          register: (map: Record<string, (data: unknown) => Promise<void>>) => {
            Object.assign(registeredHandlers, map);
          },
        }) as unknown as Lark.EventDispatcher,
      onEvent: async (ev) => {
        receivedEvents.push(ev);
      },
    });

    expect(Object.keys(registeredHandlers)).toContain("application.bot.menu_v6");
    expect(Object.keys(registeredHandlers)).not.toContain("card.action.trigger");
    expect(Object.keys(FEISHU_BOT_MENU_KEY_COMMANDS)).toEqual([
      "dalton:menu:main",
      "dalton:menu:workspace",
      "dalton:menu:new",
      "dalton:menu:stop",
    ]);

    const menuHandler = registeredHandlers["application.bot.menu_v6"]!;
    await menuHandler({
      event_id: "evt_menu_1",
      event_key: "dalton:menu:workspace",
      operator: {
        operator_name: "Alice",
        operator_id: { open_id: "ou_alice_menu" },
      },
      timestamp: 1733000000,
    });
    // Duplicate event_id is deduplicated
    await menuHandler({
      event_id: "evt_menu_1",
      event_key: "dalton:menu:workspace",
      operator: {
        operator_name: "Alice",
        operator_id: { open_id: "ou_alice_menu" },
      },
    });
    // Unknown event_key or missing open_id is ignored
    await menuHandler({
      event_id: "evt_menu_unknown",
      event_key: "dalton:menu:unknown",
      operator: { operator_id: { open_id: "ou_alice_menu" } },
    });
    await menuHandler({
      event_id: "evt_menu_no_user",
      event_key: "dalton:menu:main",
      operator: {},
    });

    expect(receivedEvents).toHaveLength(1);
    expect(receivedEvents[0]).toMatchObject({
      platform: "feishu",
      platformUserId: "ou_alice_menu",
      platformUsername: "Alice",
      chatType: "dm",
      chatAddress: "feishu:@me",
      threadScopeKey: "dm:ou_alice_menu",
      messageId: "menu:evt_menu_1",
      text: "/workspace",
      commandText: "/workspace",
    });

    // Nested header/event envelope shape is also supported
    expect(
      parseFeishuBotMenuEvent({
        header: { event_id: "evt_nested_2", tenant_key: "tenant_1" },
        event: {
          event_key: "dalton:menu:stop",
          operator: { operator_id: { open_id: "ou_nested" } },
        },
      }),
    ).toMatchObject({
      messageId: "menu:evt_nested_2",
      platformUserId: "ou_nested",
      platformTenantKey: "tenant_1",
      commandText: "/stop",
    });

    await handle.stop();
  });

  it("executes all 4 menu actions via I-3 with message_id=menu:<event_id> and sends plain-text /<workspace> list via im.message.create (no reply to synthetic id)", async () => {
    const createCalls: Array<Record<string, unknown>> = [];
    const replyCalls: Array<Record<string, unknown>> = [];
    const mockLarkClient = {
      im: {
        message: {
          create: vi.fn(async (params: Record<string, unknown>) => {
            createCalls.push(params);
            return { code: 0, data: { message_id: `om_out_${createCalls.length}` } };
          }),
          reply: vi.fn(async (params: Record<string, unknown>) => {
            replyCalls.push(params);
            return { code: 0, data: { message_id: `om_reply_${replyCalls.length}` } };
          }),
        },
      },
    } as unknown as Lark.Client;

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_menu_test",
      appSecret: "sec_menu_test",
      botOpenId: "ou_bot",
      client: mockLarkClient,
      wsClientFactory: () => ({
        start: async () => undefined,
        close: () => undefined,
      }),
      eventDispatcherFactory: () =>
        ({
          register: () => undefined,
        }) as unknown as Lark.EventDispatcher,
    });
    await feishuAdapter.start();

    const adapters = new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishuAdapter]]);
    const { backend } = createOrchestratorHarness(adapters);
    const sessionRequests: I3SessionCommandRequest[] = [];

    vi.mocked(backend.sessionCommand).mockImplementation(
      async (req): Promise<I3SessionCommandResponse> => {
        sessionRequests.push(req);
        if (req.cmd === "workspace_list") {
          return {
            ok: true,
            linked: true,
            allowed: true,
            dalton_user_id: USER_ID,
            is_home: false,
            home_workspace_id: HOME_WS_ID,
            current_workspace_id: WS_ALPHA_ID,
            current_workspace_name: "宏观策略",
            workspaces: [
              { workspace_id: WS_ALPHA_ID, name: "宏观策略" },
              { workspace_id: WS_BETA_ID, name: "消费研究" },
              {
                workspace_id: "33333333-3333-4333-8333-333333333333",
                name: "unbind",
              },
            ],
            generation: 2,
          };
        }
        if (req.cmd === "workspace_switch") {
          return {
            ok: true,
            linked: true,
            allowed: true,
            dalton_user_id: USER_ID,
            is_home: true,
            home_workspace_id: HOME_WS_ID,
            workspace_id: HOME_WS_ID,
            workspace_name: "Chief of Staff",
            switched: true,
            generation: 3,
          };
        }
        if (req.cmd === "new") {
          return {
            ok: true,
            linked: true,
            allowed: true,
            dalton_user_id: USER_ID,
            is_home: true,
            home_workspace_id: HOME_WS_ID,
            workspace_id: HOME_WS_ID,
            workspace_name: "Chief of Staff",
            generation: 4,
          };
        }
        return {
          ok: true,
          linked: true,
          allowed: true,
          dalton_user_id: USER_ID,
          thread_id: null,
          run_id: null,
          generation: 4,
        };
      },
    );

    vi.mocked(backend.authorizeAndClaimDelivery).mockImplementation(async (req) => ({
      claim_status: "claimed",
      platform: req.platform,
      target_address: req.target ?? "feishu:@me",
      recipient_id: "ou_alice_menu",
      dm_recipient_platform_user_id: "ou_alice_menu",
      is_current: true,
      delivery_attempt: 1,
      home_workspace_id: HOME_WS_ID,
    }));

    const menuEvents: Array<{ key: string; id: string }> = [
      { key: "dalton:menu:workspace", id: "e_ws" },
      { key: "dalton:menu:main", id: "e_main" },
      { key: "dalton:menu:new", id: "e_new" },
      { key: "dalton:menu:stop", id: "e_stop" },
    ];
    for (const item of menuEvents) {
      await feishuAdapter.receiveRawBotMenuEvent({
        event_id: item.id,
        event_key: item.key,
        operator: { operator_id: { open_id: "ou_alice_menu" } },
      });
    }

    expect(sessionRequests.map((r) => [r.cmd, r.message_id, r.scope_key])).toEqual([
      ["workspace_list", "menu:e_ws", "dm:ou_alice_menu"],
      ["workspace_switch", "menu:e_main", "dm:ou_alice_menu"],
      ["new", "menu:e_new", "dm:ou_alice_menu"],
      ["stop", "menu:e_stop", "dm:ou_alice_menu"],
    ]);

    // Never tries to call `im.message.reply` with synthetic `menu:*` id
    expect(replyCalls).toHaveLength(0);
    expect(createCalls).toHaveLength(4);

    // `dalton:menu:workspace` returns plain-text post with `/<工作区名>` commands (no interactive button card)
    // and safely uses `/workspace unbind` instead of `/unbind` when a workspace collides with a built-in command
    const wsCreate = createCalls[0] as { data: { msg_type: string; content: string } };
    expect(wsCreate.data.msg_type).toBe("post");
    expect(wsCreate.data.content).toContain("/宏观策略");
    expect(wsCreate.data.content).toContain("/消费研究");
    expect(wsCreate.data.content).toContain("/workspace unbind");
    expect(wsCreate.data.content).not.toContain("`/unbind`");
    expect(wsCreate.data.content).toContain("/main");

    await feishuAdapter.stop();
  });

  it("includes Feishu bot menu self-check hint in feishu-registrar sync output while keeping the 4 v7 commands", async () => {
    const fetchImpl: typeof fetch = vi.fn(async (input) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (url.endsWith("/open-apis/auth/v3/tenant_access_token/internal")) {
        return new Response(
          JSON.stringify({ code: 0, tenant_access_token: "t-token-safe-123" }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/open-apis/application/v7/app_slash_commands")) {
        return new Response(
          JSON.stringify({
            code: 0,
            data: {
              items: [
                { command_id: "c1", command: "main", description: { default_value: "返回 Chief of Staff" } },
                { command_id: "c2", command: "workspace", description: { default_value: "查看可访问的工作区" } },
                { command_id: "c3", command: "new", description: { default_value: "在当前工作区新建会话" } },
                { command_id: "c4", command: "stop", description: { default_value: "停止当前任务" } },
              ],
              has_more: false,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      throw new Error(`Unexpected URL: ${url}`);
    }) as unknown as typeof fetch;

    const preview = await syncFeishuNativeCommands({
      appId: "cli_preview_test",
      appSecret: "sec_preview_test",
      mode: "preview",
      fetchImpl,
    });
    expect(preview.ok).toBe(true);
    expect(preview.plan.map((p) => p.name)).toEqual(["main", "workspace", "new", "stop"]);
    expect(preview.notes).toContain(FEISHU_BOT_MENU_CHECK_NOTE);
    expect(FEISHU_BOT_MENU_CHECK_NOTE).toContain("application.bot.menu_v6");
    expect(FEISHU_BOT_MENU_CHECK_NOTE).not.toContain("card.action.trigger");

    const applied = await syncFeishuNativeCommands({
      appId: "cli_preview_test",
      appSecret: "sec_preview_test",
      mode: "apply",
      fetchImpl,
    });
    expect(applied.ok).toBe(true);
    expect(applied.notes).toContain(FEISHU_BOT_MENU_CHECK_NOTE);
  });
});

describe("Channel Phase 2 Batch 4 Step 1 — Discord empty-arg /workspace StringSelect & MESSAGE_COMPONENT switching", () => {
  it("parses MESSAGE_COMPONENT (type=3) for dlt:ws:select and rejects unsupported custom_id or malformed values", async () => {
    const valid = await parseDiscordInteractionCreate(
      {
        id: "inter-comp-1",
        application_id: APP_ID,
        type: DISCORD_INTERACTION_TYPE_MESSAGE_COMPONENT,
        token: "tok-comp-1",
        guild_id: GUILD_ID,
        channel_id: CHANNEL_ID,
        channel: { id: CHANNEL_ID, type: 0, guild_id: GUILD_ID },
        member: { user: { id: USER_DISCORD_ID, username: "alice" } },
        data: {
          custom_id: DISCORD_WORKSPACE_SELECT_CUSTOM_ID,
          component_type: DISCORD_COMPONENT_TYPE_STRING_SELECT,
          values: [WS_ALPHA_ID],
        },
      },
      { verifiedApplicationId: APP_ID },
    );
    expect(valid.ok).toBe(true);
    if (valid.ok) {
      expect(valid.interaction.kind).toBe("message_component");
      if (valid.interaction.kind === "message_component") {
        expect(valid.interaction.customId).toBe("dlt:ws:select");
        expect(valid.interaction.values).toEqual([WS_ALPHA_ID]);
      }
    }

    const unknownCustomId = await parseDiscordInteractionCreate(
      {
        id: "inter-comp-2",
        application_id: APP_ID,
        type: DISCORD_INTERACTION_TYPE_MESSAGE_COMPONENT,
        token: "tok-comp-2",
        channel_id: CHANNEL_ID,
        user: { id: USER_DISCORD_ID, username: "alice" },
        data: {
          custom_id: "dlt:other:button",
          component_type: DISCORD_COMPONENT_TYPE_STRING_SELECT,
          values: ["x"],
        },
      },
      { verifiedApplicationId: APP_ID },
    );
    expect(unknownCustomId).toMatchObject({
      ok: false,
      reason: "unsupported_component_custom_id",
    });

    const emptyValues = await parseDiscordInteractionCreate(
      {
        id: "inter-comp-3",
        application_id: APP_ID,
        type: DISCORD_INTERACTION_TYPE_MESSAGE_COMPONENT,
        token: "tok-comp-3",
        channel_id: CHANNEL_ID,
        user: { id: USER_DISCORD_ID, username: "alice" },
        data: {
          custom_id: DISCORD_WORKSPACE_SELECT_CUSTOM_ID,
          component_type: DISCORD_COMPONENT_TYPE_STRING_SELECT,
          values: [],
        },
      },
      { verifiedApplicationId: APP_ID },
    );
    expect(emptyValues).toMatchObject({
      ok: false,
      reason: "invalid_component_data",
    });
  });

  it("caps StringSelect at 25 options (Home + 24 workspaces) and reports truncation", () => {
    const many = Array.from({ length: 26 }, (_, i) => ({
      workspace_id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`,
      name: `研究工作区-${i + 1}`,
    }));
    const built = buildDiscordWorkspaceSelectComponents({
      workspaces: many,
      currentWorkspaceId: many[1]!.workspace_id,
      homeWorkspaceId: HOME_WS_ID,
      isCurrentHome: false,
    });
    expect(built.truncated).toBe(true);
    expect(built.optionCount).toBe(DISCORD_SELECT_MAX_OPTIONS);
    expect(built.totalCandidateCount).toBe(27);

    const row = built.components[0] as {
      type: number;
      components: Array<{
        type: number;
        custom_id: string;
        options: Array<{ label: string; value: string; default?: boolean }>;
      }>;
    };
    expect(row.type).toBe(DISCORD_COMPONENT_TYPE_ACTION_ROW);
    const select = row.components[0]!;
    expect(select.type).toBe(DISCORD_COMPONENT_TYPE_STRING_SELECT);
    expect(select.custom_id).toBe(DISCORD_WORKSPACE_SELECT_CUSTOM_ID);
    expect(select.options).toHaveLength(25);
    expect(select.options[0]).toEqual({
      label: "Home (Chief of Staff)",
      value: DISCORD_WORKSPACE_SELECT_HOME_VALUE,
      default: false,
    });
    expect(select.options[2]).toEqual({
      label: "研究工作区-2",
      value: many[1]!.workspace_id,
      default: true,
    });
  });

  it("returns ephemeral StringSelect on empty /workspace (with >25 hint when truncated) and switches via DEFERRED_UPDATE_MESSAGE on selection", async () => {
    const interactionCalls: Array<{
      method: string;
      url: string;
      body: Record<string, unknown>;
    }> = [];

    const interactionHttpClient = new DiscordInteractionHttpClient({
      fetchImpl: (async (input: string | URL | Request, init?: RequestInit) => {
        const url =
          typeof input === "string"
            ? input
            : input instanceof URL
              ? input.toString()
              : input.url;
        interactionCalls.push({
          method: init?.method ?? "GET",
          url,
          body: init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {},
        });
        return new Response(null, { status: 204 });
      }) as typeof fetch,
    });

    const restFetch = vi.fn(async (input: string | URL | Request) => {
      const url =
        typeof input === "string"
          ? input
          : input instanceof URL
            ? input.toString()
            : input.url;
      if (url.endsWith("/oauth2/applications/@me")) {
        return new Response(JSON.stringify({ id: APP_ID }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const adapter = new DiscordChannelAdapter({
      botToken: "Bot.test.token",
      botUserId: "999999999999999999",
      applicationId: APP_ID,
      fetchImpl: restFetch as unknown as typeof fetch,
      interactionHttpClient,
    });
    await adapter.ensureApplicationIdentityVerified();

    const adapters = new Map<ChannelPlatform, ChannelAdapter>([["discord", adapter]]);
    const { backend } = createOrchestratorHarness(adapters);

    const manyWorkspaces = Array.from({ length: 26 }, (_, i) => ({
      workspace_id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`,
      name: `量化工作区-${i + 1}`,
    }));
    const targetWs = manyWorkspaces[0]!;
    let currentWsId: string | null = null;

    vi.mocked(backend.sessionCommand).mockImplementation(
      async (req): Promise<I3SessionCommandResponse> => {
        if (req.cmd === "workspace_list") {
          return {
            ok: true,
            linked: true,
            allowed: true,
            dalton_user_id: USER_ID,
            is_home: currentWsId === null,
            home_workspace_id: HOME_WS_ID,
            current_workspace_id: currentWsId ?? HOME_WS_ID,
            current_workspace_name:
              currentWsId === null ? "Chief of Staff" : targetWs.name,
            workspaces: manyWorkspaces,
            generation: 1,
          };
        }
        if (req.cmd === "workspace_switch") {
          if (req.target_kind === "home") {
            currentWsId = null;
            return {
              ok: true,
              linked: true,
              allowed: true,
              dalton_user_id: USER_ID,
              is_home: true,
              home_workspace_id: HOME_WS_ID,
              workspace_id: HOME_WS_ID,
              workspace_name: "Chief of Staff",
              switched: true,
              generation: 3,
            };
          }
          currentWsId = req.workspace_id ?? null;
          return {
            ok: true,
            linked: true,
            allowed: true,
            dalton_user_id: USER_ID,
            is_home: false,
            home_workspace_id: HOME_WS_ID,
            workspace_id: targetWs.workspace_id,
            workspace_name: targetWs.name,
            switched: true,
            generation: 2,
          };
        }
        return { ok: true, linked: true, allowed: true, dalton_user_id: USER_ID };
      },
    );

    // 1. Empty-arg `/workspace` returns ephemeral response with 25-option StringSelect + >25 hint
    await adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter-ws-empty",
      application_id: APP_ID,
      type: DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND,
      token: "tok-ws-empty",
      guild_id: GUILD_ID,
      channel_id: CHANNEL_ID,
      channel: { id: CHANNEL_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: USER_DISCORD_ID, username: "alice" } },
      data: { id: "cmd-ws", name: "workspace", type: 1 },
    });

    expect(interactionCalls).toHaveLength(2);
    expect(interactionCalls[0]!.body).toEqual({
      type: 5,
      data: { flags: DISCORD_EPHEMERAL_MESSAGE_FLAG },
    });
    const listPatch = interactionCalls[1]!;
    expect(listPatch.method).toBe("PATCH");
    expect(listPatch.url).toContain(`/webhooks/${APP_ID}/tok-ws-empty/messages/@original`);
    expect(listPatch.body.flags).toBe(DISCORD_EPHEMERAL_MESSAGE_FLAG);
    const listContent = String(listPatch.body.content);
    const firstLine = listContent.split("\n")[0]!;
    expect(firstLine).toContain("超过 25");
    expect(firstLine).toContain("/workspace <名称>");
    expect(listContent).toContain("Current workspace: Home (Chief of Staff)");
    // Dropdown body must not enumerate all workspace names/IDs (prevents 2,000-char truncation)
    expect(listContent).not.toContain(manyWorkspaces[0]!.workspace_id);
    expect(listContent).not.toContain(manyWorkspaces[25]!.name);
    expect(listContent.length).toBeLessThan(300);
    const components = listPatch.body.components as Array<{
      type: number;
      components: Array<{ custom_id: string; options: unknown[] }>;
    }>;
    expect(components).toHaveLength(1);
    expect(components[0]!.components[0]!.custom_id).toBe(DISCORD_WORKSPACE_SELECT_CUSTOM_ID);
    expect(components[0]!.components[0]!.options).toHaveLength(25);

    // 2. User selects a workspace from `dlt:ws:select` -> type=6 DEFERRED_UPDATE_MESSAGE -> I-3 workspace_switch -> @original PATCH with components: []
    interactionCalls.length = 0;
    await adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter-ws-select-1",
      application_id: APP_ID,
      type: DISCORD_INTERACTION_TYPE_MESSAGE_COMPONENT,
      token: "tok-ws-select-1",
      guild_id: GUILD_ID,
      channel_id: CHANNEL_ID,
      channel: { id: CHANNEL_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: USER_DISCORD_ID, username: "alice" } },
      data: {
        custom_id: DISCORD_WORKSPACE_SELECT_CUSTOM_ID,
        component_type: DISCORD_COMPONENT_TYPE_STRING_SELECT,
        values: [targetWs.workspace_id],
      },
    });

    expect(interactionCalls).toHaveLength(2);
    expect(interactionCalls[0]!.body).toEqual({
      type: DISCORD_INTERACTION_CALLBACK_TYPE_DEFERRED_UPDATE_MESSAGE,
    });
    expect(interactionCalls[1]!.method).toBe("PATCH");
    expect(interactionCalls[1]!.body.components).toEqual([]);
    expect(String(interactionCalls[1]!.body.content)).toContain(targetWs.name);

    const lastSwitchCall = vi.mocked(backend.sessionCommand).mock.calls.at(-1)![0];
    expect(lastSwitchCall).toMatchObject({
      cmd: "workspace_switch",
      target_kind: "workspace_id",
      workspace_id: targetWs.workspace_id,
      message_id: "inter-ws-select-1",
      native_interaction: true,
    });

    // 3. User selects `home` from `dlt:ws:select` -> switches back to Chief of Staff
    interactionCalls.length = 0;
    await adapter.handleDispatch("INTERACTION_CREATE", {
      id: "inter-ws-select-home",
      application_id: APP_ID,
      type: DISCORD_INTERACTION_TYPE_MESSAGE_COMPONENT,
      token: "tok-ws-select-home",
      guild_id: GUILD_ID,
      channel_id: CHANNEL_ID,
      channel: { id: CHANNEL_ID, type: 0, guild_id: GUILD_ID },
      member: { user: { id: USER_DISCORD_ID, username: "alice" } },
      data: {
        custom_id: DISCORD_WORKSPACE_SELECT_CUSTOM_ID,
        component_type: DISCORD_COMPONENT_TYPE_STRING_SELECT,
        values: [DISCORD_WORKSPACE_SELECT_HOME_VALUE],
      },
    });

    expect(interactionCalls).toHaveLength(2);
    expect(interactionCalls[0]!.body).toEqual({
      type: DISCORD_INTERACTION_CALLBACK_TYPE_DEFERRED_UPDATE_MESSAGE,
    });
    expect(interactionCalls[1]!.body.components).toEqual([]);
    expect(String(interactionCalls[1]!.body.content)).toContain("Home (Chief of Staff)");
    expect(vi.mocked(backend.sessionCommand).mock.calls.at(-1)![0]).toMatchObject({
      cmd: "workspace_switch",
      target_kind: "home",
      workspace_query: "home",
    });
  });
});
