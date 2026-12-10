import { EventEmitter } from "node:events";
import type * as Lark from "@larksuiteoapi/node-sdk";
import { describe, expect, it } from "vitest";
import { loadConfig } from "../src/config.js";
import {
  createIsolatedFeishuTokenCache,
  FEISHU_BOT_CHATS_MAX_PAGES,
  FEISHU_CHAT_MEMBERS_MAX_PAGES,
  FEISHU_DEFAULT_CONTENT_CHARS,
  FEISHU_MAX_CONTENT_CHARS,
  FEISHU_MIN_CONTENT_CHARS,
  FeishuOpenApiClient,
  type FeishuSdkClientLike,
  type FeishuSdkRequestOptions,
  feishuPathTemplate,
  isFeishuOutcomeUnknown,
  parseFeishuToken,
  sanitizeFeishuResponsePreview,
} from "../src/feishu-openapi/client.js";
import {
  FEISHU_READ_BODY_MAX_BYTES,
  FEISHU_READ_ROUTE_PATHS,
  FeishuOpenApiService,
} from "../src/feishu-openapi/read-routes.js";
import { prepareGatewayRuntime } from "../src/main.js";
import { createGatewayApp, type GatewayApp } from "../src/server.js";
import {
  createSubsystemLogger,
  type LoggerSink,
} from "../src/shared/logger.js";
import { createMockBackend, TEST_SERVICE_TOKEN } from "./helpers.js";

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
      destroy() {
        return fakeReq;
      },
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
      end(chunk?: string | Buffer, cb?: () => void) {
        if (chunk !== undefined) {
          responseBody += Buffer.isBuffer(chunk)
            ? chunk.toString("utf8")
            : String(chunk);
        }
        this.writableEnded = true;
        cb?.();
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

function createFakeSdkClient(
  handler: (opts: FeishuSdkRequestOptions) => Promise<unknown> | unknown,
): {
  sdkClient: FeishuSdkClientLike;
  calls: FeishuSdkRequestOptions[];
} {
  const calls: FeishuSdkRequestOptions[] = [];
  const sdkClient: FeishuSdkClientLike = {
    async request(opts: FeishuSdkRequestOptions): Promise<unknown> {
      calls.push(opts);
      return await handler(opts);
    },
  };
  return { sdkClient, calls };
}

interface RecordedHttpCall {
  method: string;
  url: string;
  data?: unknown;
  params?: Record<string, unknown>;
  headers?: Record<string, unknown>;
}

function createStubBaseHttpInstance(
  handler: (call: RecordedHttpCall) => Promise<unknown> | unknown,
): {
  baseHttpInstance: Lark.HttpInstance;
  calls: RecordedHttpCall[];
} {
  const calls: RecordedHttpCall[] = [];
  const dispatch = async (call: RecordedHttpCall): Promise<unknown> => {
    calls.push(call);
    return await handler(call);
  };
  const baseHttpInstance: Lark.HttpInstance = {
    request: (async (opts: Record<string, unknown>) =>
      await dispatch({
        method: String(opts.method ?? "GET").toUpperCase(),
        url: String(opts.url ?? ""),
        data: opts.data,
        params: opts.params as Record<string, unknown> | undefined,
        headers: opts.headers as Record<string, unknown> | undefined,
      })) as Lark.HttpInstance["request"],
    get: (async (url: string, opts?: Record<string, unknown>) =>
      await dispatch({
        method: "GET",
        url,
        params: opts?.params as Record<string, unknown> | undefined,
        headers: opts?.headers as Record<string, unknown> | undefined,
      })) as Lark.HttpInstance["get"],
    post: (async (
      url: string,
      data?: unknown,
      opts?: Record<string, unknown>,
    ) =>
      await dispatch({
        method: "POST",
        url,
        data,
        params: opts?.params as Record<string, unknown> | undefined,
        headers: opts?.headers as Record<string, unknown> | undefined,
      })) as Lark.HttpInstance["post"],
    put: (async (
      url: string,
      data?: unknown,
      opts?: Record<string, unknown>,
    ) =>
      await dispatch({
        method: "PUT",
        url,
        data,
        params: opts?.params as Record<string, unknown> | undefined,
        headers: opts?.headers as Record<string, unknown> | undefined,
      })) as Lark.HttpInstance["put"],
    patch: (async (
      url: string,
      data?: unknown,
      opts?: Record<string, unknown>,
    ) =>
      await dispatch({
        method: "PATCH",
        url,
        data,
        params: opts?.params as Record<string, unknown> | undefined,
        headers: opts?.headers as Record<string, unknown> | undefined,
      })) as Lark.HttpInstance["patch"],
    delete: (async (url: string, opts?: Record<string, unknown>) =>
      await dispatch({
        method: "DELETE",
        url,
        params: opts?.params as Record<string, unknown> | undefined,
        headers: opts?.headers as Record<string, unknown> | undefined,
      })) as Lark.HttpInstance["delete"],
    head: (async (url: string, opts?: Record<string, unknown>) =>
      await dispatch({
        method: "HEAD",
        url,
        params: opts?.params as Record<string, unknown> | undefined,
        headers: opts?.headers as Record<string, unknown> | undefined,
      })) as Lark.HttpInstance["head"],
    options: (async (url: string, opts?: Record<string, unknown>) =>
      await dispatch({
        method: "OPTIONS",
        url,
        params: opts?.params as Record<string, unknown> | undefined,
        headers: opts?.headers as Record<string, unknown> | undefined,
      })) as Lark.HttpInstance["options"],
  };
  return { baseHttpInstance, calls };
}

function createRecordingLogger(): {
  logger: ReturnType<typeof createSubsystemLogger>;
  lines: string[];
} {
  const lines: string[] = [];
  const sink: LoggerSink = {
    debug: (line) => lines.push(line),
    info: (line) => lines.push(line),
    warn: (line) => lines.push(line),
    error: (line) => lines.push(line),
  };
  return {
    logger: createSubsystemLogger("test/feishu-openapi", { sink }),
    lines,
  };
}

function makeGatewayWithFeishuSdk(options: {
  sdkHandler?: (opts: FeishuSdkRequestOptions) => Promise<unknown> | unknown;
  env?: NodeJS.ProcessEnv;
  enableLease?: boolean;
  feishuReadBodyTimeoutMs?: number;
}): {
  app: GatewayApp;
  calls: FeishuSdkRequestOptions[];
  factoryCount: () => number;
} {
  const config = loadConfig({
    GATEWAY_HOST: "127.0.0.1",
    GATEWAY_PORT: "0",
    INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
    DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    DALTON_FEISHU_ENABLED: "false",
    DALTON_FEISHU_APP_ID: "cli_test_app_1",
    DALTON_FEISHU_APP_SECRET: "test-feishu-secret-value-0001",
    ...options.env,
  });
  const calls: FeishuSdkRequestOptions[] = [];
  let createdCount = 0;
  const feishuOpenApi = new FeishuOpenApiService({
    getCredentials: () => ({
      appId: config.channels.feishu.appId,
      appSecret: config.channels.feishu.appSecret,
    }),
    clientFactory: (creds, timeoutMs) => {
      createdCount += 1;
      const fake = createFakeSdkClient((opts) => {
        calls.push(opts);
        if (!options.sdkHandler) {
          return { code: 0, data: {} };
        }
        return options.sdkHandler(opts);
      });
      return new FeishuOpenApiClient({
        appId: creds.appId,
        appSecret: creds.appSecret,
        domain: creds.domain,
        timeoutMs,
        sdkClient: fake.sdkClient,
      });
    },
  });
  const app = createGatewayApp({
    config,
    backend: createMockBackend(),
    adapters: new Map(),
    feishuOpenApi,
    enableLease: options.enableLease ?? false,
    feishuReadBodyTimeoutMs: options.feishuReadBodyTimeoutMs,
  });
  return {
    app,
    calls,
    factoryCount: () => createdCount,
  };
}

describe("Feishu OpenAPI token parsing, error classification, and token cache isolation", () => {
  it("parses wiki, docx, docs, bare tokens and rejects prototype-property paths like /constructor/...", () => {
    expect(parseFeishuToken("https://x.feishu.cn/wiki/AbCd1234?from=tim")).toEqual({
      kind: "wiki",
      token: "AbCd1234",
    });
    expect(parseFeishuToken("https://x.feishu.cn/docx/DocX9876")).toEqual({
      kind: "docx",
      token: "DocX9876",
    });
    expect(parseFeishuToken("https://x.feishu.cn/docs/Legacy55#heading")).toEqual({
      kind: "docx",
      token: "Legacy55",
    });
    expect(parseFeishuToken("/wiki/LocalPath99")).toEqual({
      kind: "wiki",
      token: "LocalPath99",
    });
    expect(parseFeishuToken("bare-token-123")).toEqual({
      kind: "",
      token: "bare-token-123",
    });
    expect(parseFeishuToken("https://x.feishu.cn/messenger/xyz")).toEqual({
      kind: "",
      token: "",
    });
    expect(parseFeishuToken("/constructor/abc")).toEqual({
      kind: "",
      token: "",
    });
    expect(parseFeishuToken("https://x.feishu.cn/constructor/abc")).toEqual({
      kind: "",
      token: "",
    });
    expect(parseFeishuToken("/toString/abc")).toEqual({ kind: "", token: "" });
    expect(parseFeishuToken("/__proto__/abc")).toEqual({ kind: "", token: "" });
    expect(parseFeishuToken("")).toEqual({ kind: "", token: "" });
    expect(parseFeishuToken("   ")).toEqual({ kind: "", token: "" });
    expect(parseFeishuToken(null)).toEqual({ kind: "", token: "" });
  });

  it("treats SDK cache expiredTime as an absolute millisecond timestamp and reuses/rotates tokens properly", async () => {
    const cache = createIsolatedFeishuTokenCache();
    await cache.set("k_valid", "v1", Date.now() + 60_000, { namespace: "ns" });
    await cache.set("k_expired", "v_old", Date.now() - 10, { namespace: "ns" });
    await cache.set("k_forever", "v_inf", undefined, { namespace: "ns" });
    expect(await cache.get("k_valid", { namespace: "ns" })).toBe("v1");
    expect(await cache.get("k_expired", { namespace: "ns" })).toBeUndefined();
    expect(await cache.get("k_forever", { namespace: "ns" })).toBe("v_inf");

    let tokenSeq = 0;
    const { baseHttpInstance, calls } = createStubBaseHttpInstance((call) => {
      if (call.url.endsWith("/open-apis/auth/v3/tenant_access_token/internal")) {
        tokenSeq += 1;
        const body = call.data as { app_id?: string; app_secret?: string };
        return {
          code: 0,
          tenant_access_token: `t-issued-${tokenSeq}-${body.app_secret}`,
          expire: 7200,
        };
      }
      if (call.url.endsWith("/open-apis/bot/v3/info")) {
        return { code: 0, bot: { app_name: "Rotated Bot" } };
      }
      return { code: 0, data: {} };
    });

    const creds = {
      appId: "cli_same_app_id",
      appSecret: "secret-v1",
    };
    const service = new FeishuOpenApiService({
      getCredentials: () => creds,
      baseHttpInstance,
    });

    // 1st call fetches token with secret-v1.
    const r1 = await service.handleBotInfo({});
    expect(r1).toEqual({ status: 200, data: { ok: true, app_name: "Rotated Bot" } });
    // 2nd call reuses cached token for (cli_same_app_id, secret-v1).
    const r2 = await service.handleBotInfo({});
    expect(r2).toEqual({ status: 200, data: { ok: true, app_name: "Rotated Bot" } });

    const tokenCallsBefore = calls.filter((c) =>
      c.url.endsWith("/open-apis/auth/v3/tenant_access_token/internal"),
    );
    expect(tokenCallsBefore).toHaveLength(1);
    expect(tokenCallsBefore[0]!.data).toEqual({
      app_id: "cli_same_app_id",
      app_secret: "secret-v1",
    });

    // Rotate ONLY appSecret (appId stays identical).
    creds.appSecret = "secret-v2";
    const r3 = await service.handleBotInfo({});
    expect(r3).toEqual({ status: 200, data: { ok: true, app_name: "Rotated Bot" } });

    const tokenCallsAfter = calls.filter((c) =>
      c.url.endsWith("/open-apis/auth/v3/tenant_access_token/internal"),
    );
    expect(tokenCallsAfter).toHaveLength(2);
    expect(tokenCallsAfter[1]!.data).toEqual({
      app_id: "cli_same_app_id",
      app_secret: "secret-v2",
    });

    const botInfoCalls = calls.filter((c) =>
      c.url.endsWith("/open-apis/bot/v3/info"),
    );
    expect(botInfoCalls).toHaveLength(3);
    expect(botInfoCalls[0]!.headers?.Authorization).toBe(
      "Bearer t-issued-1-secret-v1",
    );
    expect(botInfoCalls[1]!.headers?.Authorization).toBe(
      "Bearer t-issued-1-secret-v1",
    );
    expect(botInfoCalls[2]!.headers?.Authorization).toBe(
      "Bearer t-issued-2-secret-v2",
    );
  });

  it("never leaks upstream plain-text error body in 502 responses or logs, keeping only structured metadata", async () => {
    const bodySentinel = "SENSITIVE_UPSTREAM_BODY_MARKER_DO_NOT_LEAK_9981";
    const { logger, lines } = createRecordingLogger();
    const { baseHttpInstance } = createStubBaseHttpInstance((call) => {
      if (call.url.endsWith("/open-apis/auth/v3/tenant_access_token/internal")) {
        return { code: 0, tenant_access_token: "t-valid-token-1", expire: 7200 };
      }
      if (call.url.includes("/open-apis/docx/v1/documents/doccnTarget123")) {
        const err = Object.assign(new Error("Request failed with status code 502"), {
          config: { url: call.url },
          response: {
            status: 502,
            statusText: "Bad Gateway",
            headers: {
              "content-type": "text/plain; charset=utf-8",
              "x-request-id": "req-plain-502-xyz",
            },
            data: `<html>${bodySentinel}</html>`,
          },
        });
        throw err;
      }
      return { code: 0, data: {} };
    });

    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      DALTON_FEISHU_ENABLED: "false",
      DALTON_FEISHU_APP_ID: "cli_app_err_test",
      DALTON_FEISHU_APP_SECRET: "secret-err-test-0001",
    });
    const service = new FeishuOpenApiService({
      getCredentials: () => ({
        appId: config.channels.feishu.appId,
        appSecret: config.channels.feishu.appSecret,
      }),
      baseHttpInstance,
      logger,
    });
    const app = createGatewayApp({
      config,
      backend: createMockBackend(),
      adapters: new Map(),
      feishuOpenApi: service,
      enableLease: false,
    });

    const resp = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.docRead, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: JSON.stringify({ document_id: "doccnTarget123" }),
    });
    expect(resp.status).toBe(502);
    const body = resp.json<{ ok: boolean; error: string; detail: string }>();
    expect(body.ok).toBe(false);
    expect(body.error).toBe("feishu_invalid_response");
    expect(body.detail).toContain("http_502");
    expect(body.detail).toContain(
      "path=/open-apis/docx/v1/documents/{document_id}",
    );
    expect(body.detail).toContain("x-request-id=req-plain-502-xyz");
    expect(resp.text).not.toContain(bodySentinel);
    for (const line of lines) {
      expect(line).not.toContain(bodySentinel);
    }

    // Structured JSON 400 error keeps status, path, code, msg (truncated <= 200), and x-request-id.
    const longMsg = "m".repeat(260);
    const json400 = createFakeSdkClient(async () => {
      throw {
        response: {
          status: 400,
          headers: { "x-request-id": "req-400-abc" },
          data: { code: 1770043, msg: longMsg },
        },
      };
    });
    const client400 = new FeishuOpenApiClient({
      appId: "cli_app_test123",
      appSecret: "super-secret-feishu-key",
      sdkClient: json400.sdkClient,
    });
    await expect(
      client400.getDocument("doccnSecretDoc123456"),
    ).rejects.toMatchObject({
      errorCode: "feishu_http_400",
      feishuCode: "1770043",
      logId: "req-400-abc",
      message: `http_400 path=/open-apis/docx/v1/documents/{document_id} code=1770043 msg=${"m".repeat(200)} x-request-id=req-400-abc`,
    });

    // Empty 502 -> feishu_empty_error_response (unknown outcome)
    const empty502 = createFakeSdkClient(async () => {
      throw {
        response: {
          status: 502,
          headers: { "x-request-id": "req-empty-502" },
          data: "",
        },
      };
    });
    const clientEmpty = new FeishuOpenApiClient({
      appId: "cli_app_test123",
      appSecret: "super-secret-feishu-key",
      sdkClient: empty502.sdkClient,
    });
    await expect(
      clientEmpty.getDocument("doccnSecretDoc123456"),
    ).rejects.toMatchObject({
      errorCode: "feishu_empty_error_response",
      message:
        "http_502 path=/open-apis/docx/v1/documents/{document_id} x-request-id=req-empty-502",
    });
    expect(isFeishuOutcomeUnknown("feishu_empty_error_response")).toBe(true);
    expect(isFeishuOutcomeUnknown("feishu_http_502")).toBe(true);
    expect(isFeishuOutcomeUnknown("feishu_http_400")).toBe(false);

    expect(
      feishuPathTemplate("/open-apis/wiki/v2/spaces/sp_999/nodes"),
    ).toBe("/open-apis/wiki/v2/spaces/{space_id}/nodes");
    expect(
      sanitizeFeishuResponsePreview("user ou_test_member leaked cli_app999999", {
        limit: 120,
      }),
    ).toBe("user [REDACTED] leaked [REDACTED]");
  });

  it("maps HTTP 200 non-zero tenant token errors to feishu_api_error and keeps wiki/node soft lookup consistent", async () => {
    let tokenPayload: Record<string, unknown> = {
      code: 99991663,
      msg: "app secret invalid",
    };
    const { baseHttpInstance } = createStubBaseHttpInstance((call) => {
      if (call.url.endsWith("/open-apis/auth/v3/tenant_access_token/internal")) {
        return tokenPayload;
      }
      return { code: 0, data: {} };
    });

    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      DALTON_FEISHU_ENABLED: "false",
      DALTON_FEISHU_APP_ID: "cli_token_err_app",
      DALTON_FEISHU_APP_SECRET: "secret-token-err-0001",
    });
    const service = new FeishuOpenApiService({
      getCredentials: () => ({
        appId: config.channels.feishu.appId,
        appSecret: config.channels.feishu.appSecret,
      }),
      baseHttpInstance,
    });
    const app = createGatewayApp({
      config,
      backend: createMockBackend(),
      adapters: new Map(),
      feishuOpenApi: service,
      enableLease: false,
    });

    // HTTP 200 + non-zero business code during tenant token fetch -> 502 feishu_api_error.
    const botResp = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(botResp.status).toBe(502);
    expect(botResp.json()).toMatchObject({
      ok: false,
      error: "feishu_api_error",
    });
    expect(botResp.json<{ detail: string }>().detail).toContain("code=99991663");
    expect(botResp.json<{ detail: string }>().detail).toContain(
      "msg=app secret invalid",
    );

    // wiki/node soft lookup treats feishu_api_error identically to legacy bridge -> 200 node:null.
    const wikiNodeResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.wikiNode,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify({ token: "wikToken1" }),
      },
    );
    expect(wikiNodeResp.status).toBe(200);
    expect(wikiNodeResp.json()).toEqual({
      ok: true,
      node: null,
      reason: "not_in_wiki",
    });

    // HTTP 200 + code 0 without tenant_access_token -> feishu_auth_failed.
    tokenPayload = { code: 0, msg: "ok" };
    const authFailResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.botInfo,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: "{}",
      },
    );
    expect(authFailResp.status).toBe(502);
    expect(authFailResp.json()).toMatchObject({
      ok: false,
      error: "feishu_auth_failed",
    });
  });

  it("classifies non-JSON HTTP 200 tenant token responses as feishu_invalid_response without leaking body", async () => {
    const sentinel = "TOKEN_HTML_GATEWAY_BODY_DO_NOT_LEAK";
    const { baseHttpInstance } = createStubBaseHttpInstance((call) => {
      if (call.url.endsWith("/open-apis/auth/v3/tenant_access_token/internal")) {
        return {
          data: `<html>${sentinel}</html>`,
          headers: { "x-tt-logid": "tt-log-token-nonjson" },
        };
      }
      return { code: 0, data: {} };
    });

    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      DALTON_FEISHU_ENABLED: "false",
      DALTON_FEISHU_APP_ID: "cli_token_nonjson_app",
      DALTON_FEISHU_APP_SECRET: "secret-token-nonjson-0001",
    });
    const service = new FeishuOpenApiService({
      getCredentials: () => ({
        appId: config.channels.feishu.appId,
        appSecret: config.channels.feishu.appSecret,
      }),
      baseHttpInstance,
    });
    const app = createGatewayApp({
      config,
      backend: createMockBackend(),
      adapters: new Map(),
      feishuOpenApi: service,
      enableLease: false,
    });

    const resp = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(resp.status).toBe(502);
    const body = resp.json<{ ok: boolean; error: string; detail: string }>();
    expect(body.ok).toBe(false);
    expect(body.error).toBe("feishu_invalid_response");
    expect(body.detail).toContain("http_200");
    expect(body.detail).toContain(
      "path=/open-apis/auth/v3/tenant_access_token/internal",
    );
    expect(body.detail).toContain("x-request-id=tt-log-token-nonjson");
    expect(resp.text).not.toContain(sentinel);
  });

  it("carries x-tt-logid or body log_id on HTTP 200 business errors and redacts msg before truncating to 200 chars", async () => {
    let bizResponse: unknown = {
      data: {
        code: 1770043,
        msg: `${"a".repeat(195)} t-secretTokenStraddling999`,
      },
      headers: { "x-tt-logid": "tt-log-biz-200" },
    };
    const { baseHttpInstance } = createStubBaseHttpInstance((call) => {
      if (call.url.endsWith("/open-apis/auth/v3/tenant_access_token/internal")) {
        return { code: 0, tenant_access_token: "t-valid-token-2", expire: 7200 };
      }
      return bizResponse;
    });

    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      DALTON_FEISHU_ENABLED: "false",
      DALTON_FEISHU_APP_ID: "cli_biz_err_app",
      DALTON_FEISHU_APP_SECRET: "secret-straddle-boundary-9999",
    });
    const service = new FeishuOpenApiService({
      getCredentials: () => ({
        appId: config.channels.feishu.appId,
        appSecret: config.channels.feishu.appSecret,
      }),
      baseHttpInstance,
    });
    const app = createGatewayApp({
      config,
      backend: createMockBackend(),
      adapters: new Map(),
      feishuOpenApi: service,
      enableLease: false,
    });

    // 1. Header x-tt-logid carried on HTTP 200 business error + straddling token redacted before 200-char slice.
    const r1 = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(r1.status).toBe(502);
    const b1 = r1.json<{ ok: boolean; error: string; detail: string }>();
    expect(b1.error).toBe("feishu_api_error");
    expect(b1.detail).toContain("code=1770043");
    expect(b1.detail).toContain("x-request-id=tt-log-biz-200");
    expect(b1.detail).not.toContain("t-secret");
    expect(b1.detail).not.toContain("Straddling");

    // 2. Body log_id carried when header is absent + straddling appSecret redacted before 200-char slice.
    bizResponse = {
      code: 1770044,
      msg: `${"b".repeat(195)} secret-straddle-boundary-9999`,
      log_id: "body-log-id-200",
    };
    const r2 = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(r2.status).toBe(502);
    const b2 = r2.json<{ ok: boolean; error: string; detail: string }>();
    expect(b2.error).toBe("feishu_api_error");
    expect(b2.detail).toContain("code=1770044");
    expect(b2.detail).toContain("x-request-id=body-log-id-200");
    expect(b2.detail).not.toContain("secret-straddle");

    // 3. Neither header nor body log_id -> omits x-request-id cleanly.
    bizResponse = { code: 1770045, msg: "plain refusal" };
    const r3 = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(r3.status).toBe(502);
    const b3 = r3.json<{ ok: boolean; error: string; detail: string }>();
    expect(b3.error).toBe("feishu_api_error");
    expect(b3.detail).toContain("code=1770045");
    expect(b3.detail).not.toContain("x-request-id=");
  });
});

describe("POST /internal/feishu/* read-only gateway routes", () => {
  it("enforces X-Service-Token authentication (401 on missing or invalid token)", async () => {
    const { app } = makeGatewayWithFeishuSdk({
      sdkHandler: () => ({ code: 0, bot: { app_name: "Dalton Bot" } }),
    });

    const missingResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.botInfo,
      { body: "{}" },
    );
    expect(missingResp.status).toBe(401);

    const wrongResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.botInfo,
      {
        headers: { "X-Service-Token": "wrong_token_0123456789abcdef0123456789" },
        body: "{}",
      },
    );
    expect(wrongResp.status).toBe(401);

    const okResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.botInfo,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: "{}",
      },
    );
    expect(okResp.status).toBe(200);
    expect(okResp.json()).toEqual({ ok: true, app_name: "Dalton Bot" });
  });

  it("returns 503 feishu_not_configured when Feishu credentials are absent", async () => {
    const { app } = makeGatewayWithFeishuSdk({
      env: {
        DALTON_FEISHU_APP_ID: "",
        DALTON_FEISHU_APP_SECRET: "",
      },
    });

    for (const [path, body] of [
      [FEISHU_READ_ROUTE_PATHS.botInfo, "{}"],
      [FEISHU_READ_ROUTE_PATHS.chats, "{}"],
      [
        FEISHU_READ_ROUTE_PATHS.chatMember,
        JSON.stringify({ chat_id: "oc_group_1", open_id: "ou_member_1" }),
      ],
      [FEISHU_READ_ROUTE_PATHS.docRead, JSON.stringify({ token: "doccn123" })],
      [FEISHU_READ_ROUTE_PATHS.wikiNodes, JSON.stringify({ space_id: "" })],
      [FEISHU_READ_ROUTE_PATHS.wikiNode, JSON.stringify({ token: "wikcn123" })],
    ] as const) {
      const resp = await dispatchToGateway(app, path, {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body,
      });
      expect(resp.status).toBe(503);
      expect(resp.json()).toEqual({
        ok: false,
        error: "feishu_not_configured",
      });
    }
  });

  it("serves read routes when DALTON_FEISHU_ENABLED=false, during startup before leaseReady, and rebuilds client on credential refresh", async () => {
    const { app, factoryCount } = makeGatewayWithFeishuSdk({
      enableLease: true, // leaseReady starts false until app.start() acquires a lease
      env: {
        DALTON_FEISHU_ENABLED: "false",
        DALTON_FEISHU_APP_ID: "cli_initial_app",
        DALTON_FEISHU_APP_SECRET: "secret-initial-0001",
      },
      sdkHandler: () => ({
        code: 0,
        bot: {
          app_name: "Dalton Research Bot",
          open_id: "ou_bot_internal_id",
          avatar_url: "https://example.com/avatar.png",
        },
      }),
    });

    // Inbound Feishu adapter is absent, and leaseReady is still false.
    expect(app.adapters.has("feishu")).toBe(false);

    const r1 = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(r1.status).toBe(200);
    // Only `app_name` leaves bot-info; open_id and avatar_url are stripped.
    expect(r1.json()).toEqual({ ok: true, app_name: "Dalton Research Bot" });
    expect(factoryCount()).toBe(1);

    // Second call with unchanged credentials reuses cached client.
    const r2 = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(r2.status).toBe(200);
    expect(factoryCount()).toBe(1);

    // Hot-refresh credentials on config.channels.feishu -> rebuilds client automatically.
    app.config.channels.feishu.appId = "cli_rotated_app";
    app.config.channels.feishu.appSecret = "secret-rotated-0002";
    const r3 = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(r3.status).toBe(200);
    expect(factoryCount()).toBe(2);

    // Clearing credentials drops back to 503 feishu_not_configured.
    app.config.channels.feishu.appSecret = "";
    const r4 = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(r4.status).toBe(503);
    expect(r4.json()).toEqual({ ok: false, error: "feishu_not_configured" });
  });

  it("wires feishuOpenApi in prepareGatewayRuntime even when DALTON_FEISHU_ENABLED=false", async () => {
    const runtime = await prepareGatewayRuntime({
      env: {
        GATEWAY_HOST: "127.0.0.1",
        GATEWAY_PORT: "0",
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_BACKEND_URL: "http://127.0.0.1:8000",
        DALTON_FEISHU_ENABLED: "false",
        DALTON_FEISHU_APP_ID: "cli_runtime_app",
        DALTON_FEISHU_APP_SECRET: "secret-runtime-0001",
      },
    });
    expect(runtime.adapters.has("feishu")).toBe(false);
    expect(runtime.app.feishuOpenApi.getClient()).not.toBeNull();
    expect(runtime.app.feishuOpenApi.getClient()?.appId).toBe(
      "cli_runtime_app",
    );
  });

  it("returns 502 feishu_bot_name_missing when bot-info payload lacks app_name", async () => {
    const { app } = makeGatewayWithFeishuSdk({
      sdkHandler: () => ({
        code: 0,
        bot: { open_id: "ou_only_id_no_name" },
      }),
    });

    const resp = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.botInfo, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(resp.status).toBe(502);
    expect(resp.json()).toEqual({
      ok: false,
      error: "feishu_bot_name_missing",
    });
  });

  it("paginates chats strictly by has_more and max-pages cap (10) and strips non-public fields", async () => {
    let pageNum = 0;
    const { app, calls } = makeGatewayWithFeishuSdk({
      sdkHandler: () => {
        pageNum += 1;
        if (pageNum === 1) {
          return {
            code: 0,
            data: {
              items: [
                {
                  chat_id: "chat_group_alpha",
                  name: "Alpha Desk",
                  owner_id: "ou_owner_secret",
                  description: "internal desc",
                },
              ],
              has_more: true,
              page_token: "pt_next",
            },
          };
        }
        return {
          code: 0,
          data: {
            items: [
              { chat_id: `chat_group_${pageNum}`, name: `Desk ${pageNum}` },
              { chat_id: "", name: "Empty ID ignored" },
            ],
            // Keeps has_more=true with a repeated cursor -> bounded strictly by maxPages (10).
            has_more: true,
            page_token: "pt_next",
          },
        };
      },
    });

    const resp = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.chats, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: "{}",
    });
    expect(resp.status).toBe(200);
    const body = resp.json<{
      ok: boolean;
      chats: Array<{ chat_id: string; name: string }>;
    }>();
    expect(body.ok).toBe(true);
    expect(calls).toHaveLength(FEISHU_BOT_CHATS_MAX_PAGES);
    expect(body.chats).toHaveLength(FEISHU_BOT_CHATS_MAX_PAGES);
    expect(body.chats[0]).toEqual({
      chat_id: "chat_group_alpha",
      name: "Alpha Desk",
    });
    expect(calls[0]!.params).toEqual({ page_size: 100 });
    expect(calls[1]!.params).toEqual({ page_size: 100, page_token: "pt_next" });
  });

  it("chat-member pages the group's members until the open_id is found, and rejects malformed ids", async () => {
    let pageNum = 0;
    const { app, calls } = makeGatewayWithFeishuSdk({
      sdkHandler: () => {
        pageNum += 1;
        if (pageNum === 1) {
          return {
            code: 0,
            data: {
              items: [{ member_id: "ou_someone_else" }],
              has_more: true,
              page_token: "pt_2",
            },
          };
        }
        return {
          code: 0,
          data: { items: [{ member_id: "ou_target_member" }], has_more: false },
        };
      },
    });

    const found = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.chatMember, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: JSON.stringify({ chat_id: "oc_group_1", open_id: "ou_target_member" }),
    });
    expect(found.status).toBe(200);
    expect(found.json()).toEqual({ ok: true, is_member: true });
    expect(calls).toHaveLength(2);
    expect(calls[0]!.url).toBe("/open-apis/im/v1/chats/oc_group_1/members");
    expect(calls[0]!.params).toEqual({ member_id_type: "open_id", page_size: 100 });
    expect(calls[1]!.params).toEqual({
      member_id_type: "open_id",
      page_size: 100,
      page_token: "pt_2",
    });

    pageNum = 1;
    const missing = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.chatMember, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: JSON.stringify({ chat_id: "oc_group_1", open_id: "ou_not_there" }),
    });
    expect(missing.json()).toEqual({ ok: true, is_member: false });

    for (const [body, error] of [
      [{ chat_id: "group_1", open_id: "ou_x1" }, "invalid_chat_id"],
      [{ chat_id: "oc_group_1", open_id: "" }, "invalid_open_id"],
      [{ chat_id: ["oc_group_1"], open_id: "ou_x1" }, "invalid_chat_id"],
      [{ chat_id: "oc_group_1", open_id: ["ou_x1"] }, "invalid_open_id"],
      [{ chat_id: 12345, open_id: "ou_x1" }, "invalid_chat_id"],
    ] as const) {
      const bad = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.chatMember, {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify(body),
      });
      expect(bad.status).toBe(400);
      expect(bad.json()).toEqual({ ok: false, error });
    }
  });

  it("chat-member errors instead of answering not-a-member when the member scan is incomplete", async () => {
    const cases: Array<{
      name: string;
      pages: (page: number) => unknown;
      error: string;
      calls?: number;
    }> = [
      {
        name: "missing page token while has_more",
        pages: () => ({ code: 0, data: { items: [], has_more: true } }),
        error: "feishu_members_incomplete",
      },
      {
        name: "repeated page token",
        pages: () => ({
          code: 0,
          data: { items: [{ member_id: "ou_other" }], has_more: true, page_token: "pt_same" },
        }),
        error: "feishu_members_incomplete",
        calls: 2,
      },
      {
        name: "page limit reached",
        pages: (page) => ({
          code: 0,
          data: { items: [], has_more: true, page_token: `pt_${page}` },
        }),
        error: "feishu_members_incomplete",
        calls: FEISHU_CHAT_MEMBERS_MAX_PAGES,
      },
      {
        name: "empty body",
        pages: () => ({ code: 0 }),
        error: "feishu_invalid_response",
      },
      {
        name: "items not a list",
        pages: () => ({ code: 0, data: { items: "ou_target_member", has_more: false } }),
        error: "feishu_invalid_response",
      },
    ];
    for (const testCase of cases) {
      let page = 0;
      const { app, calls } = makeGatewayWithFeishuSdk({
        sdkHandler: () => {
          page += 1;
          return testCase.pages(page);
        },
      });
      const resp = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.chatMember, {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify({ chat_id: "oc_group_1", open_id: "ou_target_member" }),
      });
      expect(resp.status, testCase.name).toBe(502);
      expect(resp.json<{ ok: boolean; error: string }>(), testCase.name).toMatchObject({
        ok: false,
        error: testCase.error,
      });
      expect(calls, testCase.name).toHaveLength(testCase.calls ?? 1);
    }
  });

  it("paginates doc/read by Unicode code points (Emoji + CJK), rejects /constructor/..., and keeps out-of-range offsets empty", async () => {
    // Each unit is 1 Emoji (2 UTF-16 code units, 1 Unicode code point) + 1 CJK char + 1 ASCII char = 3 code points.
    // 450 units = 1,350 Unicode code points (1,800 UTF-16 code units).
    const unit = "🚀中A";
    const fullContent = unit.repeat(450);
    expect(fullContent.length).toBe(1_800); // UTF-16 length
    expect(Array.from(fullContent).length).toBe(1_350); // Unicode code point length

    const { app } = makeGatewayWithFeishuSdk({
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return {
            code: 0,
            data: {
              node: {
                obj_token: "doccnEmojiDoc1",
                node_token: "wikEmoji1",
                space_id: "sp_emoji",
                title: "Wiki Fallback Title",
              },
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents/doccnEmojiDoc1") {
          return {
            code: 0,
            data: { document: { document_id: "doccnEmojiDoc1", title: "" } },
          };
        }
        if (
          opts.url === "/open-apis/docx/v1/documents/doccnEmojiDoc1/raw_content"
        ) {
          return { code: 0, data: { content: fullContent } };
        }
        return { code: 0, data: {} };
      },
    });

    // Page 1: max_chars=500 is clamped up to FEISHU_MIN_CONTENT_CHARS (1000 code points).
    const p1Resp = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.docRead, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: JSON.stringify({
        token: "https://x.feishu.cn/wiki/wikEmoji1",
        max_chars: 500,
        offset: -10,
      }),
    });
    expect(p1Resp.status).toBe(200);
    const p1 = p1Resp.json<Record<string, unknown>>();
    expect(p1.ok).toBe(true);
    expect(p1.document_id).toBe("doccnEmojiDoc1");
    expect(p1.title).toBe("Wiki Fallback Title");
    expect(p1.node_token).toBe("wikEmoji1");
    expect(p1.space_id).toBe("sp_emoji");
    expect(p1.offset).toBe(0);
    expect(p1.total_chars).toBe(1_350);
    expect(p1.truncated).toBe(true);
    expect(p1.next_offset).toBe(FEISHU_MIN_CONTENT_CHARS);
    expect(Array.from(p1.content as string).length).toBe(
      FEISHU_MIN_CONTENT_CHARS,
    );
    expect((p1.content as string).endsWith("🚀")).toBe(true);

    // Page 2: start at next_offset=1000 -> reads remaining 350 code points, starting with "中A".
    const p2Resp = await dispatchToGateway(app, FEISHU_READ_ROUTE_PATHS.docRead, {
      headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      body: JSON.stringify({
        token: "https://x.feishu.cn/wiki/wikEmoji1",
        max_chars: FEISHU_MAX_CONTENT_CHARS + 999_999,
        offset: p1.next_offset,
      }),
    });
    expect(p2Resp.status).toBe(200);
    const p2 = p2Resp.json<Record<string, unknown>>();
    expect(p2.offset).toBe(1_000);
    expect(p2.total_chars).toBe(1_350);
    expect(p2.truncated).toBe(false);
    expect(p2.next_offset).toBeNull();
    expect(Array.from(p2.content as string).length).toBe(350);
    expect((p2.content as string).startsWith("中A")).toBe(true);
    expect(`${String(p1.content)}${String(p2.content)}`).toBe(fullContent);

    // Out-of-bounds offset (normal & beyond MAX_SAFE_INTEGER) -> empty page, NEVER resets to 0.
    for (const bigOffset of [5_000, "99999999999999999999999", 1e30]) {
      const pEmptyResp = await dispatchToGateway(
        app,
        FEISHU_READ_ROUTE_PATHS.docRead,
        {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
          body: JSON.stringify({
            document_id: "doccnEmojiDoc1",
            offset: bigOffset,
          }),
        },
      );
      expect(pEmptyResp.status).toBe(200);
      const pEmpty = pEmptyResp.json<Record<string, unknown>>();
      expect(pEmpty.content).toBe("");
      expect(pEmpty.truncated).toBe(false);
      expect(pEmpty.next_offset).toBeNull();
      expect(Number(pEmpty.offset)).toBeGreaterThan(0);
    }

    // Prototype-property path & unknown URL -> 400 invalid_token.
    for (const badToken of [
      "/constructor/abc",
      "https://x.feishu.cn/constructor/abc",
      "https://x.feishu.cn/messenger/nope",
    ]) {
      const badResp = await dispatchToGateway(
        app,
        FEISHU_READ_ROUTE_PATHS.docRead,
        {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
          body: JSON.stringify({ token: badToken }),
        },
      );
      expect(badResp.status).toBe(400);
      expect(badResp.json()).toEqual({ ok: false, error: "invalid_token" });
    }
    expect(FEISHU_DEFAULT_CONTENT_CHARS).toBe(20_000);
  });

  it("lists wiki spaces when space_id is empty and lists space nodes when space_id is set", async () => {
    const { app, calls } = makeGatewayWithFeishuSdk({
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces") {
          return {
            code: 0,
            data: {
              items: [
                {
                  space_id: "sp_research",
                  name: "Research Wiki",
                  description: "Team notes",
                  visibility: "private",
                },
              ],
              has_more: false,
            },
          };
        }
        if (opts.url === "/open-apis/wiki/v2/spaces/sp_research/nodes") {
          return {
            code: 0,
            data: {
              items: [
                {
                  node_token: "n_1",
                  obj_token: "doccn_1",
                  obj_type: "docx",
                  title: "Q4 Memo",
                  space_id: "sp_research",
                  node_type: "origin",
                  origin_space_id: "",
                  parent_node_token: "n_parent",
                  has_child: true,
                },
              ],
              has_more: false,
            },
          };
        }
        return { code: 0, data: {} };
      },
    });

    const spacesResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.wikiNodes,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify({ space_id: "" }),
      },
    );
    expect(spacesResp.status).toBe(200);
    expect(spacesResp.json()).toEqual({
      ok: true,
      spaces: [
        {
          space_id: "sp_research",
          name: "Research Wiki",
          description: "Team notes",
        },
      ],
    });

    const nodesResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.wikiNodes,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify({
          space_id: "sp_research",
          parent_node_token: "n_parent",
        }),
      },
    );
    expect(nodesResp.status).toBe(200);
    expect(nodesResp.json()).toEqual({
      ok: true,
      space_id: "sp_research",
      nodes: [
        {
          node_token: "n_1",
          obj_token: "doccn_1",
          obj_type: "docx",
          title: "Q4 Memo",
          space_id: "sp_research",
          node_type: "origin",
          origin_space_id: "",
          parent_node_token: "n_parent",
          has_child: true,
        },
      ],
    });
    expect(calls[1]!.params).toEqual({
      page_size: 50,
      parent_node_token: "n_parent",
    });
  });

  it("resolves bare docx token via reverse lookup in wiki/node, keeps shortcut fields, and handles not_in_wiki", async () => {
    const { app } = makeGatewayWithFeishuSdk({
      sdkHandler: (opts) => {
        if (opts.url !== "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 0, data: {} };
        }
        const token = opts.params?.token;
        const objType = opts.params?.obj_type;
        if (token === "doccnBare1") {
          if (objType === "docx") {
            return {
              code: 0,
              data: {
                node: {
                  node_token: "wikReverse1",
                  obj_token: "doccnBare1",
                  obj_type: "docx",
                  title: "Doc Inside Wiki",
                  space_id: "sp_whitelisted",
                  node_type: "shortcut",
                  origin_space_id: "sp_origin",
                  parent_node_token: "",
                  has_child: false,
                },
              },
            };
          }
          // Plain wiki lookup misses with API error -> triggers docx reverse lookup.
          return { code: 1310004, msg: "node not found" };
        }
        if (token === "orphanDoc") {
          return { code: 1310004, msg: "node not found" };
        }
        if (token === "netBoom") {
          throw new Error("ECONNRESET");
        }
        return { code: 0, data: {} };
      },
    });

    // Bare docx token -> reverse lookup succeeds and preserves shortcut fields.
    const reverseResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.wikiNode,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify({ token: "doccnBare1" }),
      },
    );
    expect(reverseResp.status).toBe(200);
    expect(reverseResp.json()).toEqual({
      ok: true,
      node: {
        node_token: "wikReverse1",
        obj_token: "doccnBare1",
        obj_type: "docx",
        title: "Doc Inside Wiki",
        space_id: "sp_whitelisted",
        node_type: "shortcut",
        origin_space_id: "sp_origin",
        parent_node_token: "",
        has_child: false,
      },
    });

    // Non-wiki cloud doc -> 200 { ok: true, node: null, reason: "not_in_wiki" }.
    const orphanResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.wikiNode,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify({ token: "orphanDoc" }),
      },
    );
    expect(orphanResp.status).toBe(200);
    expect(orphanResp.json()).toEqual({
      ok: true,
      node: null,
      reason: "not_in_wiki",
    });

    // Transport error must NOT silently degrade to not_in_wiki -> 502 feishu_network_error.
    const netResp = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.wikiNode,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify({ token: "netBoom" }),
      },
    );
    expect(netResp.status).toBe(502);
    expect(netResp.json()).toMatchObject({
      ok: false,
      error: "feishu_network_error",
    });

    // Missing or prototype-property token -> 400 invalid_token.
    for (const body of ["{}", JSON.stringify({ token: "/constructor/x" })]) {
      const invalidResp = await dispatchToGateway(
        app,
        FEISHU_READ_ROUTE_PATHS.wikiNode,
        {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
          body,
        },
      );
      expect(invalidResp.status).toBe(400);
      expect(invalidResp.json()).toEqual({ ok: false, error: "invalid_token" });
    }
  });

  it("writes 408 request_timeout response before destroying the request on body read timeout", async () => {
    const { app } = makeGatewayWithFeishuSdk({
      feishuReadBodyTimeoutMs: 25,
    });
    const timeline: string[] = [];
    let releaseStream: (() => void) | null = null;

    const result = await new Promise<{
      status: number;
      headers: Record<string, string>;
      body: string;
    }>((resolveRes) => {
      const stalledIter = async function* () {
        await new Promise<void>((resolveWait) => {
          releaseStream = resolveWait;
        });
      };
      const reqEvents = new EventEmitter();
      const fakeReq = Object.assign(stalledIter(), {
        method: "POST",
        url: FEISHU_READ_ROUTE_PATHS.botInfo,
        headers: { "x-service-token": TEST_SERVICE_TOKEN },
        once: reqEvents.once.bind(reqEvents),
        off: reqEvents.off.bind(reqEvents),
        destroy() {
          timeline.push("req.destroy");
          releaseStream?.();
          return fakeReq;
        },
      });
      const resEvents = new EventEmitter();
      let statusCode = 0;
      const respHeaders: Record<string, string> = {};
      let responseBody = "";
      const fakeRes = {
        writableEnded: false,
        destroyed: false,
        socket: {},
        once: resEvents.once.bind(resEvents),
        off: resEvents.off.bind(resEvents),
        writeHead(
          code: number,
          headers?: Record<string, string | number | string[]>,
        ) {
          statusCode = code;
          timeline.push(`writeHead:${code}`);
          if (headers) {
            for (const [hk, hv] of Object.entries(headers)) {
              respHeaders[hk.toLowerCase()] = Array.isArray(hv)
                ? hv.join(", ")
                : String(hv);
            }
          }
          return this;
        },
        end(chunk?: string | Buffer, cb?: () => void) {
          if (chunk !== undefined) {
            responseBody += Buffer.isBuffer(chunk)
              ? chunk.toString("utf8")
              : String(chunk);
          }
          this.writableEnded = true;
          timeline.push("res.end");
          cb?.();
          resEvents.emit("finish");
          resolveRes({
            status: statusCode,
            headers: respHeaders,
            body: responseBody,
          });
        },
      };
      app.server.emit("request", fakeReq, fakeRes);
    });

    expect(result.status).toBe(408);
    expect(result.headers.connection).toBe("close");
    expect(JSON.parse(result.body)).toEqual({
      ok: false,
      error: "request_timeout",
    });
    expect(timeline).toEqual(["writeHead:408", "res.end", "req.destroy"]);
  });

  it("rejects malformed JSON, non-object JSON, and oversized bodies (> 256 KiB)", async () => {
    const { app } = makeGatewayWithFeishuSdk({});

    const malformed = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.botInfo,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: "{bad json",
      },
    );
    expect(malformed.status).toBe(400);
    expect(malformed.json()).toEqual({ ok: false, error: "invalid_json" });

    const arrayBody = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.botInfo,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: "[]",
      },
    );
    expect(arrayBody.status).toBe(400);
    expect(arrayBody.json()).toEqual({ ok: false, error: "invalid_json" });

    const oversized = await dispatchToGateway(
      app,
      FEISHU_READ_ROUTE_PATHS.docRead,
      {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        body: JSON.stringify({
          token: "a".repeat(FEISHU_READ_BODY_MAX_BYTES + 128),
        }),
      },
    );
    expect(oversized.status).toBe(413);
    expect(oversized.json()).toEqual({
      ok: false,
      error: "payload_too_large",
    });
  });
});
