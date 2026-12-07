import { EventEmitter } from "node:events";
import { gzipSync } from "node:zlib";
import { afterEach, describe, expect, it, vi } from "vitest";
import { verifyBearerToken } from "../src/auth.js";
import { loadConfig } from "../src/config.js";
import {
  DISCORD_HISTORY_MCP_MAX_BODY_BYTES,
  DISCORD_HISTORY_MCP_PATH,
  DISCORD_HISTORY_RESEARCH_TOOL,
  DiscordHistoryMcpHandler,
  parseDiscordHistoryRetryAfterSeconds,
  redactBotToken,
} from "../src/discord-history-mcp.js";
import { createGatewayApp, type GatewayApp } from "../src/server.js";
import {
  createSubsystemLogger,
  type LoggerSink,
} from "../src/shared/logger.js";
import type { ChannelPlatform } from "../src/types.js";
import { FakeChannelAdapter } from "../src/channels/fake-adapter.js";
import {
  createMockBackend,
  TEST_SERVICE_TOKEN,
  USER_ID,
} from "./helpers.js";

const MCP_TOKEN = "discord_history_dedicated_mcp_token_0123456789abcdef";
const BOT_TOKEN = "BotSecretToken_9f3aDISCORD";
const CHANNEL = "1482004383544639531";
const MARKER = "DISCORD_BODY_MARKER";
const AUTHOR_SECRET = "DISCORD_AUTHOR_SECRET";
const CDN_URL = "https://cdn.discordapp.com/attachments/1/note.pdf?sig=1";

interface DispatchedResponse {
  status: number;
  headers: Record<string, string>;
  text: string;
  json<T = unknown>(): T;
}

async function dispatchToGateway(
  app: GatewayApp,
  path: string,
  options: {
    method?: string;
    headers?: Record<string, string>;
    body?: string;
  } = {},
): Promise<DispatchedResponse> {
  const normalizedHeaders: Record<string, string> = {};
  for (const [k, v] of Object.entries(options.headers ?? {})) {
    normalizedHeaders[k.toLowerCase()] = v;
  }
  const bodyText = options.body ?? "";
  return await new Promise<DispatchedResponse>((resolveRes) => {
    const reqIter = async function* () {
      if (bodyText.length > 0) {
        yield Buffer.from(bodyText, "utf8");
      }
    };
    const reqEvents = new EventEmitter();
    const fakeReq = Object.assign(reqIter(), {
      method: options.method ?? "POST",
      url: path,
      headers: normalizedHeaders,
      once: reqEvents.once.bind(reqEvents),
      off: reqEvents.off.bind(reqEvents),
    });
    const resEvents = new EventEmitter();
    let statusCode = 200;
    const respHeaders: Record<string, string> = {};
    let responseBody = "";
    const fakeRes = {
      writableEnded: false,
      destroyed: false,
      once: resEvents.once.bind(resEvents),
      off: resEvents.off.bind(resEvents),
      writeHead(
        code: number,
        headers?: Record<string, string | number | string[]>,
      ) {
        statusCode = code;
        if (headers) {
          for (const [hk, hv] of Object.entries(headers)) {
            respHeaders[hk.toLowerCase()] = Array.isArray(hv)
              ? hv.join(", ")
              : String(hv);
          }
        }
        return this;
      },
      end(chunk?: string | Buffer) {
        if (chunk !== undefined) {
          responseBody += Buffer.isBuffer(chunk)
            ? chunk.toString("utf8")
            : String(chunk);
        }
        this.writableEnded = true;
        resolveRes({
          status: statusCode,
          headers: respHeaders,
          text: responseBody,
          json<T = unknown>(): T {
            return JSON.parse(responseBody) as T;
          },
        });
      },
    };
    app.server.emit("request", fakeReq, fakeRes);
  });
}

function createRecordingLogger(): {
  logger: ReturnType<typeof createSubsystemLogger>;
  logs: string[];
  warns: string[];
} {
  const logs: string[] = [];
  const warns: string[] = [];
  const sink: LoggerSink = {
    info: (line) => {
      logs.push(line);
    },
    warn: (line) => {
      logs.push(line);
      warns.push(line);
    },
    error: (line) => {
      logs.push(line);
    },
  };
  return {
    logger: createSubsystemLogger("test/discord-history-mcp", { sink }),
    logs,
    warns,
  };
}

function makeGatewayForMcp(options?: {
  env?: NodeJS.ProcessEnv;
  fetchImpl?: typeof fetch;
  sleepFn?: (ms: number, signal?: AbortSignal) => Promise<void>;
  nowFn?: () => number;
}): GatewayApp {
  const config = loadConfig({
    GATEWAY_HOST: "127.0.0.1",
    GATEWAY_PORT: "0",
    INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
    DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    DALTON_DISCORD_HISTORY_MCP_TOKEN: MCP_TOKEN,
    DALTON_DISCORD_HISTORY_CHANNELS: CHANNEL,
    DALTON_DISCORD_BOT_TOKEN: BOT_TOKEN,
    ...(options?.env ?? {}),
  });
  const backend = createMockBackend();
  const adapters = new Map<ChannelPlatform, FakeChannelAdapter>([
    ["feishu", new FakeChannelAdapter("feishu", 2000)],
    ["discord", new FakeChannelAdapter("discord", 2000)],
    ["weixin", new FakeChannelAdapter("weixin", 2000)],
  ]);
  return createGatewayApp({
    config,
    backend,
    adapters,
    fetchImpl: options?.fetchImpl,
    discordHistorySleepFn: options?.sleepFn ?? (async () => undefined),
    nowFn: options?.nowFn,
  });
}

function makeJsonResponse(
  status: number,
  body: unknown,
  headers?: Record<string, string>,
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json",
      ...(headers ?? {}),
    },
  });
}

async function rpcCall(
  app: GatewayApp,
  payload: unknown,
  token: string = MCP_TOKEN,
): Promise<DispatchedResponse> {
  return await dispatchToGateway(app, DISCORD_HISTORY_MCP_PATH, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
    },
    body: typeof payload === "string" ? payload : JSON.stringify(payload),
  });
}

async function callResearchTool(
  app: GatewayApp,
  args: Record<string, unknown>,
  toolName = "research",
): Promise<{
  rpc: Record<string, unknown>;
  payload: Record<string, unknown>;
  isError: boolean;
}> {
  const resp = await rpcCall(app, {
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: {
      name: toolName,
      arguments: args,
    },
  });
  expect(resp.status).toBe(200);
  const rpc = resp.json<Record<string, unknown>>();
  const result = rpc.result as {
    content: Array<{ type: string; text: string }>;
    structuredContent: Record<string, unknown>;
    isError: boolean;
  };
  const parsedText = JSON.parse(result.content[0]!.text) as Record<
    string,
    unknown
  >;
  expect(parsedText).toEqual(result.structuredContent);
  return { rpc, payload: parsedText, isError: result.isError };
}

describe("Discord History MCP endpoint (/mcp/discord-history)", () => {
  const appsToStop: GatewayApp[] = [];

  afterEach(async () => {
    while (appsToStop.length > 0) {
      const app = appsToStop.pop()!;
      await app.stop();
    }
  });

  // ① MCP JSON-RPC protocol & HTTP semantics
  it("handles initialize, notifications/initialized (202), ping, tools/list, unknown method (-32601), GET/DELETE (405), and malformed/oversized bodies", async () => {
    const app = makeGatewayForMcp();
    appsToStop.push(app);

    for (const version of ["2024-11-05", "2025-03-26", "2025-11-25"]) {
      const initResp = await rpcCall(app, {
        jsonrpc: "2.0",
        id: 1,
        method: "initialize",
        params: { protocolVersion: version },
      });
      expect(initResp.status).toBe(200);
      expect(initResp.headers["content-type"]).toContain("application/json");
      expect(initResp.json()).toEqual({
        jsonrpc: "2.0",
        id: 1,
        result: {
          protocolVersion: version,
          capabilities: { tools: {} },
          serverInfo: { name: "dalton_discord_history", version: "0.1.0" },
        },
      });
    }

    const fallbackInit = await rpcCall(app, {
      jsonrpc: "2.0",
      id: "init-fallback",
      method: "initialize",
      params: { protocolVersion: "2099-01-01" },
    });
    expect(fallbackInit.status).toBe(200);
    expect(
      fallbackInit.json<{ result: { protocolVersion: string } }>().result
        .protocolVersion,
    ).toBe("2025-03-26");

    const notifNoId = await rpcCall(app, {
      jsonrpc: "2.0",
      method: "notifications/initialized",
    });
    expect(notifNoId.status).toBe(202);
    expect(notifNoId.text).toBe("");

    const notifNullId = await rpcCall(app, {
      jsonrpc: "2.0",
      id: null,
      method: "notifications/initialized",
    });
    expect(notifNullId.status).toBe(202);
    expect(notifNullId.text).toBe("");

    const pingResp = await rpcCall(app, {
      jsonrpc: "2.0",
      id: 2,
      method: "ping",
    });
    expect(pingResp.status).toBe(200);
    expect(pingResp.json()).toEqual({
      jsonrpc: "2.0",
      id: 2,
      result: {},
    });

    const listResp = await rpcCall(app, {
      jsonrpc: "2.0",
      id: 3,
      method: "tools/list",
    });
    expect(listResp.status).toBe(200);
    expect(listResp.json()).toEqual({
      jsonrpc: "2.0",
      id: 3,
      result: {
        tools: [DISCORD_HISTORY_RESEARCH_TOOL],
      },
    });
    expect(
      Object.keys(DISCORD_HISTORY_RESEARCH_TOOL.inputSchema.properties),
    ).toEqual([
      "route",
      "operation",
      "channel_id",
      "after",
      "limit",
      "timeout",
    ]);

    const unknownResp = await rpcCall(app, {
      jsonrpc: "2.0",
      id: 4,
      method: "server/discover",
    });
    expect(unknownResp.status).toBe(200);
    expect(unknownResp.json()).toEqual({
      jsonrpc: "2.0",
      id: 4,
      error: { code: -32601, message: "Method not found" },
    });

    for (const method of ["GET", "DELETE"]) {
      const resp = await dispatchToGateway(app, DISCORD_HISTORY_MCP_PATH, {
        method,
        headers: { Authorization: `Bearer ${MCP_TOKEN}` },
      });
      expect(resp.status).toBe(405);
      expect(resp.headers.allow).toBe("POST");
    }

    const badJson = await rpcCall(app, "{not valid json");
    expect(badJson.status).toBe(400);
    expect(badJson.json<{ error: { code: number } }>().error.code).toBe(-32700);

    const arrayBody = await rpcCall(app, [
      { jsonrpc: "2.0", id: 1, method: "ping" },
    ]);
    expect(arrayBody.status).toBe(400);
    expect(arrayBody.json<{ error: { code: number } }>().error.code).toBe(
      -32600,
    );

    const hugeBody = "x".repeat(DISCORD_HISTORY_MCP_MAX_BODY_BYTES + 1);
    const tooLarge = await rpcCall(app, hugeBody);
    expect(tooLarge.status).toBe(413);
    expect(tooLarge.json<{ error: { code: number } }>().error.code).toBe(
      -32600,
    );
  });

  // ② Parameter validation, route trimming, unknown_parameters, invalid_operation, whitelist, missing botToken, empty page
  it("matches legacy bridge parameter validation, unknown_parameters, invalid_operation hints, route trimming, source_missing, and empty page", async () => {
    const fetchSpy = vi.fn<typeof fetch>();
    const app = makeGatewayForMcp({ fetchImpl: fetchSpy });
    appsToStop.push(app);

    const expectParamRejected = async (
      args: Record<string, unknown>,
      expectedHint: string,
      expectedErrorCode = "invalid_arguments",
      toolName = "research",
      expectDataNull = true,
    ) => {
      const { payload, isError } = await callResearchTool(app, args, toolName);
      const dumped = JSON.stringify(payload);
      expect(isError).toBe(true);
      expect(payload.ok).toBe(false);
      expect(payload.status).toBe("invalid_arguments");
      expect(payload.error_code).toBe(expectedErrorCode);
      expect(payload.error_category).toBe("参数错误");
      expect(payload.hint).toBe(expectedHint);
      if (expectDataNull) {
        expect(payload.data).toBeNull();
      } else {
        expect(payload).not.toHaveProperty("data");
      }
      expect(payload._declared_sources).toEqual([]);
      expect(payload._sources).toEqual([]);
      expect(dumped).not.toContain(BOT_TOKEN);
      return payload;
    };

    // Tool name & route checks (route-contract errors omit `data`)
    await expectParamRejected(
      { route: "discord-history", channel_id: CHANNEL },
      "dalton_discord_history 只支持 route='discord-history'。",
      "invalid_route",
      "other_tool",
      false,
    );
    await expectParamRejected(
      { route: "wrong-route", channel_id: CHANNEL },
      "dalton_discord_history 只支持 route='discord-history'。",
      "invalid_route",
      "research",
      false,
    );
    // A non-string route is never coerced into a valid one
    await expectParamRejected(
      { route: ["discord-history"], channel_id: CHANNEL },
      "dalton_discord_history 只支持 route='discord-history'。",
      "invalid_route",
      "research",
      false,
    );

    // Missing route -> missing_required_parameters without `data`
    const missingRoute = await expectParamRejected(
      { channel_id: CHANNEL },
      "请传入必填参数 route（支持的值: ['discord-history']；也接受别名 source/channel/provider）后重试。",
      "missing_required_parameters",
      "research",
      false,
    );
    expect(missingRoute.missing_parameters).toEqual(["route"]);
    expect(missingRoute.accepted_routes).toEqual(["discord-history"]);

    // Conflicting alias -> parameter_conflict without `data`
    await expectParamRejected(
      {
        route: "discord-history",
        op: "list_messages",
        operation: "search",
        channel_id: CHANNEL,
      },
      "参数 'operation' 存在正名与别名冲突（op='list_messages', operation='search'）；请统一使用标准参数名 'operation' 并只传一个值后重试。",
      "parameter_conflict",
      "research",
      false,
    );

    // Invalid operation (both canonical `operation` and alias `op`) matches legacy bridge route-contract error and omits `data`
    const invalidOp = await expectParamRejected(
      { route: "discord-history", op: "search", channel_id: CHANNEL },
      "请将 operation 改为 ['list_messages'] 之一（可调用 catalog(route='discord-history') 查看完整参数说明与示例）。",
      "invalid_operation",
      "research",
      false,
    );
    expect(invalidOp.accepted_operations).toEqual(["list_messages"]);
    expect(invalidOp.accepted_parameters).toEqual([
      "after",
      "channel_id",
      "limit",
      "operation",
      "route",
    ]);
    expect(invalidOp.error).toBe(
      "[参数错误] 路由 'discord-history' 不支持 operation='search'。支持的操作: ['list_messages']；接受的参数: ['after', 'channel_id', 'limit', 'operation', 'route']。",
    );

    // Unknown extra parameters rejected before Discord HTTP with legacy unknown_parameters contract (no `data`)
    // Also verifies botToken inside unknown parameter keys and values is recursively redacted
    const unknownParam = await expectParamRejected(
      {
        route: "discord-history",
        operation: "list_messages",
        channel_id: CHANNEL,
        before: "123",
        [`extra_${BOT_TOKEN}`]: `val_${BOT_TOKEN}`,
      },
      `请移除或修正未知参数 ['before', 'extra_[redacted]']，仅使用 ['after', 'channel_id', 'limit', 'operation', 'route'] 中的参数（不确定参数时先查 catalog(route='discord-history')）。`,
      "unknown_parameters",
      "research",
      false,
    );
    expect(unknownParam.accepted_parameters).toEqual([
      "after",
      "channel_id",
      "limit",
      "operation",
      "route",
    ]);
    expect(unknownParam.error).toBe(
      "[参数错误] 路由 'discord-history'（operation='list_messages'）收到不认识的参数: ['before', 'extra_[redacted]']。该操作接受的参数: ['after', 'channel_id', 'limit', 'operation', 'route']。",
    );
    expect(
      (unknownParam.normalized_params as Record<string, unknown>)[
        "extra_[redacted]"
      ],
    ).toBe("val_[redacted]");
    expect(JSON.stringify(unknownParam)).not.toContain(BOT_TOKEN);

    // channel_id checks
    await expectParamRejected(
      { route: "discord-history", operation: "list_messages" },
      "channel_id 需要是 1 到 32 位数字。",
    );
    await expectParamRejected(
      { route: "discord-history", operation: "list_messages", channel_id: 123 },
      "channel_id 需要是 1 到 32 位数字。",
    );
    await expectParamRejected(
      {
        route: "discord-history",
        operation: "list_messages",
        channel_id: "12a",
      },
      "channel_id 需要是 1 到 32 位数字。",
    );

    // Whitelist check
    await expectParamRejected(
      {
        route: "discord-history",
        operation: "list_messages",
        channel_id: "999",
      },
      "频道不在 DALTON_DISCORD_HISTORY_CHANNELS 白名单。",
    );

    // after checks
    for (const badAfter of ["12a", 100, true]) {
      await expectParamRejected(
        {
          route: "discord-history",
          operation: "list_messages",
          channel_id: CHANNEL,
          after: badAfter,
        },
        "after 需要是数字雪花 ID 字符串。",
      );
    }

    // limit checks
    for (const badLimit of [0, 101, true, 1.5, "10"]) {
      await expectParamRejected(
        {
          route: "discord-history",
          operation: "list_messages",
          channel_id: CHANNEL,
          limit: badLimit,
        },
        "limit 需要是 1 到 100 的整数。",
      );
    }

    expect(fetchSpy).not.toHaveBeenCalled();

    // Empty whitelist fails closed
    const emptyWhitelistApp = makeGatewayForMcp({
      env: { DALTON_DISCORD_HISTORY_CHANNELS: "" },
      fetchImpl: fetchSpy,
    });
    appsToStop.push(emptyWhitelistApp);
    const wlDenied = await callResearchTool(emptyWhitelistApp, {
      route: "discord-history",
      operation: "list_messages",
      channel_id: CHANNEL,
    });
    expect(wlDenied.payload.hint).toBe(
      "频道不在 DALTON_DISCORD_HISTORY_CHANNELS 白名单。",
    );
    expect(fetchSpy).not.toHaveBeenCalled();

    // Missing botToken -> source_missing
    const noBotApp = makeGatewayForMcp({
      env: { DALTON_DISCORD_BOT_TOKEN: "" },
      fetchImpl: fetchSpy,
    });
    appsToStop.push(noBotApp);
    const missingToken = await callResearchTool(noBotApp, {
      route: "discord-history",
      operation: "list_messages",
      channel_id: CHANNEL,
      limit: 1,
      timeout: 15,
    });
    expect(missingToken.isError).toBe(true);
    expect(missingToken.payload).toEqual({
      ok: false,
      status: "source_missing",
      error_code: "source_missing",
      error_category: "上游不可用",
      hint: "渠道网关没有 DALTON_DISCORD_BOT_TOKEN。",
      error: "[上游不可用] 渠道网关没有 DALTON_DISCORD_BOT_TOKEN。",
      data: null,
      normalized_params: {
        route: "discord-history",
        operation: "list_messages",
        channel_id: CHANNEL,
        limit: 1,
      },
      _declared_sources: [],
      _sources: [],
    });
    expect(fetchSpy).not.toHaveBeenCalled();

    // Trimmed route ("  discord-history  "), default limit, whitespace after, empty page -> ok: true
    fetchSpy.mockResolvedValueOnce(makeJsonResponse(200, []));
    const emptyPage = await callResearchTool(app, {
      route: "  discord-history  ",
      channel_id: CHANNEL,
      after: "   ",
      timeout: 10,
    });
    expect(emptyPage.isError).toBe(false);
    expect(emptyPage.payload).toEqual({
      ok: true,
      status: "ok",
      data: {
        messages: [],
        has_more: false,
        message_count: 0,
      },
      normalized_params: {
        route: "  discord-history  ",
        channel_id: CHANNEL,
        after: "   ",
      },
      _declared_sources: [],
      _sources: [],
    });
    expect(emptyPage.payload).not.toHaveProperty("empty_reason");
    expect(String(fetchSpy.mock.calls[0]?.[0])).toBe(
      `https://discord.com/api/v10/channels/${CHANNEL}/messages?limit=100`,
    );

    // Legacy bridge alias normalization: `mode: "fetch"`, `op: "list_messages"`, `count: 10`, `source` route alias
    fetchSpy.mockResolvedValueOnce(makeJsonResponse(200, []));
    const aliasedCall = await callResearchTool(app, {
      source: "discord-history",
      op: "list_messages",
      mode: "fetch",
      channel_id: CHANNEL,
      count: 10,
    });
    expect(aliasedCall.isError).toBe(false);
    expect(aliasedCall.payload.ok).toBe(true);
    expect(aliasedCall.payload.normalized_params).toEqual({
      route: "discord-history",
      operation: "list_messages",
      mode: "fetch",
      channel_id: CHANNEL,
      limit: 10,
    });
    expect(String(fetchSpy.mock.calls[1]?.[0])).toBe(
      `https://discord.com/api/v10/channels/${CHANNEL}/messages?limit=10`,
    );
  });

  // ③ Normalization, ascending snowflake sort, has_more, _declared_sources/_sources parity, pre-truncation redaction, code-point title truncation, RequestClient transport
  it("normalizes, sorts ascending by BigInt snowflake, aligns _declared_sources/_sources with legacy bridge, redacts tokens straddling 300-char cutoff, and truncates title by Unicode code points", async () => {
    const straddlingContent = `${"a".repeat(295)}${BOT_TOKEN}tail`;
    const emojiBoundaryContent = `${"a".repeat(299)}😀z`;
    const rawMessages = [
      {
        id: "1482004383544639902",
        timestamp: "2026-11-15T00:00:00Z",
        content: emojiBoundaryContent,
        author: { id: "66", bot: false },
      },
      {
        id: "1482004383544639901",
        timestamp: "2026-11-14T08:00:00Z",
        content: straddlingContent,
        author: { id: "55", bot: false },
        attachments: [
          {
            id: "9",
            filename: `leak_${BOT_TOKEN}.pdf`,
            content_type: "application/pdf",
            size: 10,
            url: CDN_URL,
          },
        ],
      },
      {
        id: "1482004383544639900",
        timestamp: "2026-11-13T15:04:05.000000+00:00",
        content: `alpha ${BOT_TOKEN} omega\nsecond line kept in title`,
        author: { id: "42", username: AUTHOR_SECRET, bot: false },
        attachments: [
          {
            id: "7",
            filename: "note.pdf",
            content_type: "application/pdf",
            size: 12,
            url: CDN_URL,
            proxy_url: "https://media.discordapp.net/DISCORD_PROXY_URL_DROP",
            height: 10,
          },
        ],
        embeds: [
          { description: "DISCORD_EMBED_SECRET" },
          {
            url: "https://example.test/a",
            title: "Title",
            description: "DISCORD_EMBED_SECRET",
          },
        ],
      },
      {
        id: 100,
        content: "",
        timestamp: "2026-11-12T01:02:03+00:00",
        attachments: [
          {
            id: "8",
            filename: "deck.pdf",
            content_type: "application/pdf",
            size: 5,
            url: CDN_URL,
          },
        ],
      },
      {
        id: "1482004383544639899",
        content: "",
        timestamp: "",
        author: { id: "99", bot: true },
      },
      "not-a-message",
    ];

    const gzipped = gzipSync(Buffer.from(JSON.stringify(rawMessages), "utf8"));
    const fetchSpy = vi.fn<typeof fetch>(async () => {
      return new Response(gzipped, {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const app = makeGatewayForMcp({ fetchImpl: fetchSpy });
    appsToStop.push(app);

    const { payload, isError } = await callResearchTool(app, {
      route: "discord-history",
      operation: "list_messages",
      channel_id: CHANNEL,
      after: "50",
      limit: 6,
    });

    expect(isError).toBe(false);
    expect(payload.ok).toBe(true);
    expect(payload.status).toBe("ok");
    expect(payload).not.toHaveProperty("empty_reason");

    const data = payload.data as {
      messages: Array<Record<string, unknown>>;
      has_more: boolean;
      message_count: number;
    };
    expect(Object.keys(data).sort()).toEqual([
      "has_more",
      "message_count",
      "messages",
    ]);
    expect(data.has_more).toBe(true);
    expect(data.message_count).toBe(5);
    expect(data.messages.map((m) => m.id)).toEqual([
      "100",
      "1482004383544639899",
      "1482004383544639900",
      "1482004383544639901",
      "1482004383544639902",
    ]);

    const msg3 = data.messages[2]!;
    expect(msg3.content).toBe(
      "alpha [redacted] omega\nsecond line kept in title",
    );
    expect(msg3.author_id).toBe("42");
    expect(msg3.author_is_bot).toBe(false);
    expect(
      Object.keys((msg3.attachments as Array<Record<string, unknown>>)[0]!),
    ).toEqual(["id", "filename", "content_type", "size", "url"]);
    expect(msg3.embeds).toEqual([
      { url: "https://example.test/a", title: "Title" },
    ]);

    const msg4 = data.messages[3]!;
    expect(
      ((msg4.attachments as Array<Record<string, unknown>>)[0]!).filename,
    ).toBe("leak_[redacted].pdf");

    // Both _declared_sources and _sources present and identical to legacy bridge contract
    const sources = payload._sources as Array<Record<string, unknown>>;
    const declaredSources = payload._declared_sources as Array<
      Record<string, unknown>
    >;
    expect(declaredSources).toEqual(sources);
    expect(sources).toHaveLength(5);

    // Empty content falls back to `Discord {id}`, as_of is YYYY-MM-DD
    expect(sources[0]).toEqual({
      document_id: `discord-history:${CHANNEL}:100`,
      identifier: `discord-history:${CHANNEL}:100`,
      route: "discord-history",
      source_type: "community_post",
      identity: "internal_note",
      detail: "internal_note",
      tier: null,
      publisher: "Discord",
      provider: "discord-history:Discord",
      title: "Discord 100",
      as_of: "2026-11-12",
      as_of_basis: "publish_time",
      url: null,
      private: true,
      independent: true,
    });
    // Missing timestamp -> empty string as_of
    expect(sources[1]!.title).toBe("Discord 1482004383544639899");
    expect(sources[1]!.as_of).toBe("");
    // Multiline content preserved in full (up to 300 chars)
    expect(sources[2]!.title).toBe(
      "alpha [redacted] omega\nsecond line kept in title",
    );
    expect(sources[2]!.as_of).toBe("2026-11-13");
    // Token straddling 300-char cutoff was redacted BEFORE truncation (not even prefix leaks)
    const straddlingTitle = String(sources[3]!.title);
    expect(Array.from(straddlingTitle).length).toBe(300);
    expect(straddlingTitle).toBe(`${"a".repeat(295)}[reda`);
    expect(straddlingTitle).not.toContain(BOT_TOKEN.slice(0, 5));

    // Title truncated by Unicode code points: 299 'a' + '😀' + 'z' keeps intact emoji (300 code points, 301 UTF-16 units)
    const emojiTitle = String(sources[4]!.title);
    expect(Array.from(emojiTitle).length).toBe(300);
    expect(emojiTitle).toBe(`${"a".repeat(299)}😀`);

    // Verify zero leaks across entire serialized payload
    const dumped = JSON.stringify(payload);
    expect(dumped).not.toContain(BOT_TOKEN);
    expect(dumped).not.toContain(BOT_TOKEN.slice(0, 8));
    expect(dumped).not.toContain(AUTHOR_SECRET);
    expect(dumped).not.toContain("DISCORD_PROXY_URL_DROP");
    expect(dumped).not.toContain("DISCORD_EMBED_SECRET");
    expect(JSON.stringify(sources)).not.toContain("cdn.discordapp.com");

    // Verify request went through channels/discord/rest.ts RequestClient transport
    const [reqUrl, reqInit] = fetchSpy.mock.calls[0]!;
    expect(String(reqUrl)).toBe(
      `https://discord.com/api/v10/channels/${CHANNEL}/messages?limit=6&after=50`,
    );
    const reqHeaders = new Headers(reqInit?.headers);
    expect(reqHeaders.get("Authorization")).toBe(`Bot ${BOT_TOKEN}`);
    expect(reqHeaders.get("User-Agent")).toBe("DaltonChannelGateway (discord)");
  });

  // ④ 429 single retry, whole-call timeout budget, client disconnect cancellation, upstream errors, redaction
  it("shares timeout budget across 429 backoff and retry, cancels backoff on client disconnect, maps upstream errors safely, and redacts logs", async () => {
    // Retry-After parser unit checks (header first, body fallback, 60s cap, default 1s, negative clamped to 0)
    expect(
      parseDiscordHistoryRetryAfterSeconds(new Headers({ "Retry-After": "2.5" }), {
        retry_after: 30,
      }),
    ).toBe(2.5);
    expect(
      parseDiscordHistoryRetryAfterSeconds(new Headers({ "Retry-After": "120" }), {
        retry_after: 9,
      }),
    ).toBe(60);
    expect(
      parseDiscordHistoryRetryAfterSeconds(new Headers(), { retry_after: 4 }),
    ).toBe(4);
    expect(
      parseDiscordHistoryRetryAfterSeconds(new Headers(), { message: "slow" }),
    ).toBe(1);
    expect(
      parseDiscordHistoryRetryAfterSeconds(new Headers({ "Retry-After": "-3" }), {}),
    ).toBe(0);

    let fakeNow = 10_000;
    const delays: number[] = [];
    const fetchSpy = vi.fn<typeof fetch>();
    const { logger, logs } = createRecordingLogger();

    const handler = new DiscordHistoryMcpHandler({
      getExpectedToken: () => MCP_TOKEN,
      getAllowedChannels: () => new Set([CHANNEL]),
      getBotToken: () => BOT_TOKEN,
      fetchImpl: fetchSpy,
      nowFn: () => fakeNow,
      sleepFn: async (ms, signal) => {
        if (signal?.aborted) {
          const abortErr = new Error("Aborted");
          abortErr.name = "AbortError";
          throw abortErr;
        }
        delays.push(ms);
        fakeNow += ms;
      },
      logger,
    });

    const call = (
      args: Record<string, unknown> = {},
      externalSignal?: AbortSignal,
    ) =>
      handler.callTool(
        "research",
        {
          route: "discord-history",
          operation: "list_messages",
          channel_id: CHANNEL,
          limit: 1,
          ...args,
        },
        externalSignal,
      );

    // 429 within budget -> Retry-After header wins over body -> succeeds on 2nd attempt
    fetchSpy
      .mockResolvedValueOnce(
        makeJsonResponse(
          429,
          { message: MARKER, retry_after: 30, token: BOT_TOKEN },
          { "Retry-After": "2.5" },
        ),
      )
      .mockResolvedValueOnce(
        makeJsonResponse(200, [
          {
            id: "20",
            content: `secret ${BOT_TOKEN}`,
            timestamp: "2026-11-13T00:00:00Z",
          },
        ]),
      );
    const recovered = await call({ timeout: 10 });
    expect(recovered.ok).toBe(true);
    expect(delays).toEqual([2500]);
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(JSON.stringify(recovered)).not.toContain(BOT_TOKEN);
    expect(JSON.stringify(recovered)).toContain("[redacted]");

    // 429 within budget -> second 429 returns rate_limited
    delays.length = 0;
    fetchSpy.mockClear();
    fetchSpy
      .mockResolvedValueOnce(
        makeJsonResponse(
          429,
          { retry_after: 9, message: MARKER },
          { "Retry-After": "3" },
        ),
      )
      .mockResolvedValueOnce(
        makeJsonResponse(429, { message: MARKER, token: BOT_TOKEN }),
      );
    const limited = await call({ timeout: 10 });
    expect(limited.ok).toBe(false);
    expect(limited.status).toBe("rate_limited");
    expect(limited.ok === false && limited.error_code).toBe("rate_limited");
    expect(limited.ok === false && limited.error_category).toBe("权限或额度");
    expect(limited.ok === false && limited.hint).toBe(
      "退避一次后仍然被限流。",
    );
    expect(delays).toEqual([3000]);
    expect(fetchSpy).toHaveBeenCalledTimes(2);

    // 429 backoff exceeds remaining whole-call timeout budget -> returns timeout without sleeping or retrying
    delays.length = 0;
    fetchSpy.mockClear();
    fetchSpy.mockImplementationOnce(async () => {
      fakeNow += 3000; // 3s spent out of 5s budget -> 2s left
      return makeJsonResponse(429, { retry_after: 2.5 });
    });
    const budgetExceeded = await call({ timeout: 5 });
    expect(budgetExceeded.ok).toBe(false);
    expect(budgetExceeded.status).toBe("timeout");
    expect(budgetExceeded.ok === false && budgetExceeded.hint).toBe(
      "Discord 历史读取超时。",
    );
    expect(delays).toEqual([]);
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // Second 429 stalls while reading response body and exhausts budget -> returns `timeout` (NOT `rate_limited`)
    delays.length = 0;
    fetchSpy.mockClear();
    const stalledBody = new ReadableStream<Uint8Array>({
      start() {
        // Intentionally never emits or closes until cancelled on timeout
      },
      cancel() {
        fakeNow += 150;
      },
    });
    fetchSpy
      .mockResolvedValueOnce(
        makeJsonResponse(429, { retry_after: 0.9 }, { "Retry-After": "0.9" }),
      )
      .mockResolvedValueOnce(
        new Response(stalledBody, {
          status: 429,
          headers: { "Content-Type": "application/json" },
        }),
      );
    const second429BodyTimeout = await call({ timeout: 1 });
    expect(second429BodyTimeout.ok).toBe(false);
    expect(second429BodyTimeout.status).toBe("timeout");
    expect(
      second429BodyTimeout.ok === false && second429BodyTimeout.error_code,
    ).toBe("timeout");
    expect(second429BodyTimeout.ok === false && second429BodyTimeout.hint).toBe(
      "Discord 历史读取超时。",
    );
    expect(delays).toEqual([900]);
    expect(fetchSpy).toHaveBeenCalledTimes(2);

    // Client disconnect during pending 429 retry backoff cancels wait immediately without sending 2nd fetch
    fetchSpy.mockClear();
    const realAbortHandler = new DiscordHistoryMcpHandler({
      getExpectedToken: () => MCP_TOKEN,
      getAllowedChannels: () => new Set([CHANNEL]),
      getBotToken: () => BOT_TOKEN,
      fetchImpl: fetchSpy,
      logger,
    });
    fetchSpy.mockResolvedValueOnce(
      makeJsonResponse(429, { retry_after: 10 }),
    );
    const disconnectController = new AbortController();
    const pendingCall = realAbortHandler.callTool(
      "research",
      {
        route: "discord-history",
        operation: "list_messages",
        channel_id: CHANNEL,
        limit: 1,
        timeout: 30,
      },
      disconnectController.signal,
    );
    // Let first fetch resolve and enter sleepWithAbort, then simulate client disconnect
    await new Promise((r) => setTimeout(r, 15));
    disconnectController.abort(new Error("client_disconnected"));
    const abortedResult = await pendingCall;
    expect(abortedResult.ok).toBe(false);
    expect(abortedResult.status).toBe("timeout");
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // 401 & 403 -> not_authorized
    for (const status of [401, 403]) {
      fetchSpy.mockResolvedValueOnce(
        makeJsonResponse(status, { message: MARKER, token: BOT_TOKEN }),
      );
      const denied = await call();
      expect(denied.ok).toBe(false);
      expect(denied.status).toBe("not_authorized");
      expect(denied.ok === false && denied.error_code).toBe("not_authorized");
      expect(denied.ok === false && denied.error_category).toBe("权限或额度");
      expect(denied.ok === false && denied.hint).toBe(
        "Discord 拒绝了这次读取。",
      );
      expect(JSON.stringify(denied)).not.toContain(MARKER);
      expect(JSON.stringify(denied)).not.toContain(BOT_TOKEN);
    }

    // 503 -> upstream_error with HTTP status integer only
    fetchSpy.mockResolvedValueOnce(
      makeJsonResponse(503, { message: MARKER, token: BOT_TOKEN }),
    );
    const unavailable = await call();
    expect(unavailable.ok).toBe(false);
    expect(unavailable.status).toBe("upstream_error");
    expect(unavailable.ok === false && unavailable.error_category).toBe(
      "上游不可用",
    );
    expect(unavailable.ok === false && unavailable.hint).toBe(
      "Discord 历史读取失败，HTTP 状态 503。",
    );
    expect(JSON.stringify(unavailable)).not.toContain(MARKER);
    expect(JSON.stringify(unavailable)).not.toContain(BOT_TOKEN);

    // 200 non-array -> upstream_error without HTTP status
    fetchSpy.mockResolvedValueOnce(
      makeJsonResponse(200, { message: MARKER, token: BOT_TOKEN }),
    );
    const nonArray = await call();
    expect(nonArray.ok).toBe(false);
    expect(nonArray.status).toBe("upstream_error");
    expect(nonArray.ok === false && nonArray.hint).toBe(
      "Discord 历史读取失败。",
    );

    // TimeoutError -> timeout
    const timeoutErr = new Error(`slow ${BOT_TOKEN} ${MARKER}`);
    timeoutErr.name = "TimeoutError";
    fetchSpy.mockRejectedValueOnce(timeoutErr);
    const timedOut = await call();
    expect(timedOut.ok).toBe(false);
    expect(timedOut.status).toBe("timeout");
    expect(timedOut.ok === false && timedOut.error_code).toBe("timeout");
    expect(timedOut.ok === false && timedOut.hint).toBe(
      "Discord 历史读取超时。",
    );

    // Network error -> upstream_error without raw error text
    fetchSpy.mockRejectedValueOnce(
      new TypeError(`connect failed ${BOT_TOKEN} ${MARKER}`),
    );
    const netErr = await call();
    expect(netErr.ok).toBe(false);
    expect(netErr.status).toBe("upstream_error");
    expect(netErr.ok === false && netErr.hint).toBe("Discord 历史读取失败。");

    // Verify logs never leak botToken, marker, or message content
    const allLogs = logs.join("\n");
    expect(allLogs).not.toContain(BOT_TOKEN);
    expect(allLogs).not.toContain(MARKER);
    expect(allLogs).not.toContain("secret ");

    // Direct redactBotToken check covers both keys and nested values
    expect(
      redactBotToken(
        { [`k_${BOT_TOKEN}`]: `x ${BOT_TOKEN}`, b: [`y ${BOT_TOKEN}`] },
        BOT_TOKEN,
      ),
    ).toEqual({ "k_[redacted]": "x [redacted]", b: ["y [redacted]"] });
  });

  // ⑤ Bidirectional token isolation, config invariants, auth-before-503 during shutdown
  it("enforces bidirectional token isolation, config invariants, lease-free startup access, and auth-before-503 during shutdown", async () => {
    expect(verifyBearerToken(undefined, MCP_TOKEN)).toBe(false);
    expect(verifyBearerToken(`Bearer ${MCP_TOKEN}`, "")).toBe(false);
    expect(verifyBearerToken("Bearer short_token", "short_token")).toBe(false);
    expect(verifyBearerToken(MCP_TOKEN, MCP_TOKEN)).toBe(false);
    expect(verifyBearerToken(`Bot ${MCP_TOKEN}`, MCP_TOKEN)).toBe(false);
    expect(
      verifyBearerToken(`Bearer ${"z".repeat(MCP_TOKEN.length)}`, MCP_TOKEN),
    ).toBe(false);
    expect(verifyBearerToken(`Bearer ${MCP_TOKEN}`, MCP_TOKEN)).toBe(true);

    expect(() =>
      loadConfig({
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_DISCORD_HISTORY_MCP_TOKEN: "too_short_token",
      }),
    ).toThrow(/at least 32/);

    expect(() =>
      loadConfig({
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_DISCORD_HISTORY_MCP_TOKEN: TEST_SERVICE_TOKEN,
      }),
    ).toThrow(/must not equal INTERNAL_SERVICE_TOKEN/);

    expect(() =>
      loadConfig({
        GATEWAY_HOST: "0.0.0.0",
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_DISCORD_HISTORY_MCP_TOKEN: MCP_TOKEN,
      }),
    ).toThrow(/127\.0\.0\.1/);

    const { logger, warns } = createRecordingLogger();
    const cfg = loadConfig(
      {
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_DISCORD_HISTORY_MCP_TOKEN: MCP_TOKEN,
        DALTON_DISCORD_HISTORY_CHANNELS: " 111 , bad-id , 222 , , 333x ",
      },
      logger,
    );
    expect([...cfg.discordHistoryChannels]).toEqual(["111", "222"]);
    expect(warns).toHaveLength(1);

    const app = makeGatewayForMcp();
    appsToStop.push(app);

    // Works before leaseReady
    const preLeasePing = await rpcCall(app, {
      jsonrpc: "2.0",
      id: 1,
      method: "ping",
    });
    expect(preLeasePing.status).toBe(200);

    // X-Service-Token calling /mcp/discord-history -> 401
    const serviceTokenOnMcp = await dispatchToGateway(
      app,
      DISCORD_HISTORY_MCP_PATH,
      {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping" }),
      },
    );
    expect(serviceTokenOnMcp.status).toBe(401);
    expect(serviceTokenOnMcp.json()).toEqual({ error: "unauthorized" });

    const serviceTokenAsBearer = await rpcCall(
      app,
      { jsonrpc: "2.0", id: 1, method: "ping" },
      TEST_SERVICE_TOKEN,
    );
    expect(serviceTokenAsBearer.status).toBe(401);

    // DALTON_DISCORD_HISTORY_MCP_TOKEN calling /agent/settings -> 401
    const mcpTokenAsService = await dispatchToGateway(app, "/agent/settings", {
      method: "GET",
      headers: {
        "X-Service-Token": MCP_TOKEN,
        "X-User-Id": USER_ID,
      },
    });
    expect(mcpTokenAsService.status).toBe(401);

    const mcpTokenAsBearerOnSettings = await dispatchToGateway(
      app,
      "/agent/settings",
      {
        method: "GET",
        headers: {
          Authorization: `Bearer ${MCP_TOKEN}`,
          "X-User-Id": USER_ID,
        },
      },
    );
    expect(mcpTokenAsBearerOnSettings.status).toBe(401);

    // Unconfigured DALTON_DISCORD_HISTORY_MCP_TOKEN -> 401
    const disabledMcpApp = makeGatewayForMcp({
      env: { DALTON_DISCORD_HISTORY_MCP_TOKEN: "" },
    });
    appsToStop.push(disabledMcpApp);
    const unconfiguredResp = await rpcCall(disabledMcpApp, {
      jsonrpc: "2.0",
      id: 1,
      method: "ping",
    });
    expect(unconfiguredResp.status).toBe(401);
    expect(unconfiguredResp.json()).toEqual({ error: "unauthorized" });

    // During shutdown (stopInProgress === true): auth runs BEFORE 503
    await app.stop();
    const unauthStoppingResp = await dispatchToGateway(
      app,
      DISCORD_HISTORY_MCP_PATH,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 98, method: "ping" }),
      },
    );
    expect(unauthStoppingResp.status).toBe(401);
    expect(unauthStoppingResp.json()).toEqual({ error: "unauthorized" });

    const authStoppingResp = await rpcCall(app, {
      jsonrpc: "2.0",
      id: 99,
      method: "ping",
    });
    expect(authStoppingResp.status).toBe(503);
    expect(authStoppingResp.json()).toEqual({
      ok: false,
      code: "gateway_stopping",
      detail: "Gateway is shutting down.",
    });
  });
});

