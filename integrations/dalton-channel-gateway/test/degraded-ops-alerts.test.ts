import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type * as Lark from "@larksuiteoapi/node-sdk";
import { describe, expect, it, vi } from "vitest";
import {
  BackendAlertsOnlyError,
  BackendHttpError,
  HttpBackendClient,
} from "../src/backend-client.js";
import type { ChannelAdapter } from "../src/channels/adapter.js";
import { FakeChannelAdapter } from "../src/channels/fake-adapter.js";
import {
  FeishuChannelAdapter,
  type FeishuWSClientLike,
} from "../src/channels/feishu/index.js";
import { loadConfig } from "../src/config.js";
import { StaleGatewayEpochError } from "../src/gateway-lease.js";
import { prepareGatewayRuntime } from "../src/main.js";
import { DEFAULT_FIXED_MESSAGES } from "../src/ops-alerts.js";
import { createGatewayApp, type GatewayApp } from "../src/server.js";
import type { ChannelPlatform } from "../src/types.js";
import { VaultBootstrapError } from "../src/vault-credentials.js";
import { createMockBackend, TEST_SERVICE_TOKEN } from "./helpers.js";

async function requestGateway(
  app: GatewayApp,
  path: string,
  init: {
    method?: string;
    headers?: Record<string, string>;
    body?: string;
  } = {},
): Promise<{ status: number; json(): Promise<Record<string, unknown>> }> {
  const method = init.method ?? "GET";
  const headers: Record<string, string> = {};
  for (const [k, v] of Object.entries(init.headers ?? {})) {
    headers[k.toLowerCase()] = v;
  }
  const bodyText = init.body ?? "";

  return await new Promise((resolveRes) => {
    const reqIter = async function* () {
      if (bodyText.length > 0) {
        yield Buffer.from(bodyText, "utf8");
      }
    };
    const fakeReq = Object.assign(reqIter(), {
      method,
      url: path,
      headers,
      socket: { remoteAddress: "127.0.0.1" },
    });
    let statusCode = 200;
    let responseBody = "";
    const fakeRes = {
      writeHead(code: number) {
        statusCode = code;
        return this;
      },
      end(chunk?: string | Buffer) {
        if (chunk !== undefined) {
          responseBody += Buffer.isBuffer(chunk)
            ? chunk.toString("utf8")
            : String(chunk);
        }
        resolveRes({
          status: statusCode,
          async json() {
            return (responseBody ? JSON.parse(responseBody) : {}) as Record<
              string,
              unknown
            >;
          },
        });
      },
    };
    app.server.emit("request", fakeReq, fakeRes);
  });
}

async function waitForCondition(
  predicate: () => Promise<boolean> | boolean,
  timeoutMs = 3_000,
  intervalMs = 20,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await predicate()) {
      return;
    }
    await new Promise((r) => setTimeout(r, intervalMs));
  }
  throw new Error(`Condition not met within ${timeoutMs}ms`);
}

function makeFakeFeishuSdk() {
  const sentMessages: Array<{
    receive_id_type: string;
    receive_id: string;
    msg_type: string;
    content: string;
  }> = [];
  const client = {
    im: {
      message: {
        create: vi.fn(
          async (req: {
            params: { receive_id_type: string };
            data: { receive_id: string; msg_type: string; content: string };
          }) => {
            sentMessages.push({
              receive_id_type: req.params.receive_id_type,
              receive_id: req.data.receive_id,
              msg_type: req.data.msg_type,
              content: req.data.content,
            });
            return {
              code: 0,
              data: { message_id: `om_alert_${sentMessages.length}` },
            };
          },
        ),
      },
    },
  } as unknown as Lark.Client;

  let wsStartCount = 0;
  let wsCloseCount = 0;
  const wsClientFactory = (): FeishuWSClientLike => {
    let connected = false;
    return {
      async start() {
        wsStartCount += 1;
        connected = true;
      },
      close() {
        wsCloseCount += 1;
        connected = false;
      },
      getConnectionStatus() {
        return { state: connected ? "connected" : "idle" };
      },
    };
  };

  return {
    client,
    sentMessages,
    wsClientFactory,
    getWsStartCount: () => wsStartCount,
    getWsCloseCount: () => wsCloseCount,
  };
}

describe("Gateway alerts-only degraded keepalive during backend outage", () => {
  it("stops all adapters on lease expiry, keeps only /health and /internal/ops-alerts (503 on others incl. /test), sends backend_down without backend, and exits once backend /health recovers", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-gw-degraded-"));
    const opsAlertsPath = join(dir, "ops-alerts.json");
    writeFileSync(
      opsAlertsPath,
      JSON.stringify({
        targets: ["feishu:chat:oc_ops_alert_group"],
        messages: {
          backend_down: "Dalton 后端服务不可用，请检查宿主机状态",
          backend_recovered: "Dalton 后端服务已恢复",
        },
      }),
    );

    const feishuSdk = makeFakeFeishuSdk();
    const backend = createMockBackend();
    let backendDown = false;
    const leaseTtlMs = 140;

    vi.mocked(backend.acquireGatewayLease).mockImplementation(async () => {
      if (backendDown) {
        throw new Error("connect ECONNREFUSED 127.0.0.1:8000");
      }
      return {
        granted: true,
        epoch: 1,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });
    vi.mocked(backend.heartbeatGatewayLease).mockImplementation(async (req) => {
      if (backendDown) {
        throw new Error("connect ECONNREFUSED 127.0.0.1:8000");
      }
      return {
        ok: true,
        epoch: req.epoch,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });

    const healthProbeUrls: string[] = [];
    const fetchImpl: typeof fetch = async (input) => {
      healthProbeUrls.push(String(input));
      if (backendDown) {
        throw new Error("connect ECONNREFUSED 127.0.0.1:8000");
      }
      return new Response(JSON.stringify({ status: "ok" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    };

    const opsAlertTargetsFetcher = vi.fn(async () => {
      if (backendDown) {
        throw new Error("connect ECONNREFUSED 127.0.0.1:8000");
      }
      return {
        ok: true,
        revision: 1,
        configured: false,
        targets: [],
      };
    });

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0001",
      botOpenId: "ou_bot_1",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });
    const discordAdapter = new FakeChannelAdapter("discord");
    const discordStopSpy = vi.spyOn(discordAdapter, "stop");

    const onLeaseLost = vi.fn();
    const onBackendRecoveredExit = vi.fn();
    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      DALTON_OPS_ALERTS_FILE: opsAlertsPath,
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
        ["discord", discordAdapter],
      ]),
      fetchImpl,
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 40,
      leaseSafetyMarginMs: 20,
      degradedHealthProbeIntervalMs: 30,
      opsAlertTargetsFetcher,
      onLeaseLost,
      onBackendRecoveredExit,
    });

    try {
      await app.start();

      // 1. Healthy startup state
      const initialHealth = await requestGateway(app, "/health", {
        headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
      });
      expect(initialHealth.status).toBe(200);
      expect(await initialHealth.json()).toEqual({ ok: true, ready: true });
      expect(feishuSdk.getWsStartCount()).toBe(1);
      expect(feishuAdapter.isConnected()).toBe(true);
      expect(discordAdapter.started).toBe(true);

      // 2. Backend goes down longer than lease TTL -> full adapter shutdown + alerts-only keepalive
      backendDown = true;
      await waitForCondition(async () => {
        const res = await requestGateway(app, "/health", {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        });
        const body = await res.json();
        return body.ready === false && body.degraded === true;
      });
      await waitForCondition(() => feishuSdk.getWsCloseCount() === 1 && discordStopSpy.mock.calls.length === 1);

      expect(onLeaseLost).not.toHaveBeenCalled();
      expect(onBackendRecoveredExit).not.toHaveBeenCalled();
      expect(app.server.listening).toBe(true);
      expect(feishuAdapter.isConnected()).toBe(false);
      expect(discordAdapter.started).toBe(false);

      // 3. All routes other than /health and /internal/ops-alerts return 503 (including /internal/ops-alerts/test)
      const testAlertRes = await requestGateway(app, "/internal/ops-alerts/test", {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ target: "feishu:chat:oc_ops_alert_group" }),
      });
      expect(testAlertRes.status).toBe(503);
      expect(await testAlertRes.json()).toMatchObject({
        ok: false,
        code: "backend_unavailable",
      });

      const targetsRes = await requestGateway(app, "/agent/targets", {
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "X-User-Id": "user_1",
        },
      });
      expect(targetsRes.status).toBe(503);
      expect(await targetsRes.json()).toMatchObject({
        ok: false,
        code: "backend_unavailable",
      });

      const sendRes = await requestGateway(app, "/agent/send", {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "X-User-Id": "user_1",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ target: "feishu:@me", text: "blocked" }),
      });
      expect(sendRes.status).toBe(503);
      expect(await sendRes.json()).toMatchObject({
        ok: false,
        code: "backend_unavailable",
      });

      const dataTaskRes = await requestGateway(
        app,
        "/internal/data-task-notifications",
        {
          method: "POST",
          headers: {
            "X-Service-Token": TEST_SERVICE_TOKEN,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({}),
        },
      );
      expect(dataTaskRes.status).toBe(503);
      expect(await dataTaskRes.json()).toMatchObject({
        ok: false,
        code: "backend_unavailable",
      });

      // 4. Watchdog sends backend_down via /internal/ops-alerts -> succeeds without touching backend
      const fetcherCallsBeforeAlert = opsAlertTargetsFetcher.mock.calls.length;
      const alertRes = await requestGateway(app, "/internal/ops-alerts", {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ code: "backend_down" }),
      });
      expect(alertRes.status).toBe(200);
      expect(await alertRes.json()).toMatchObject({
        ok: true,
        any_succeeded: true,
        code: "backend_down",
      });
      expect(opsAlertTargetsFetcher.mock.calls.length).toBe(
        fetcherCallsBeforeAlert,
      );
      expect(feishuSdk.sentMessages).toHaveLength(1);
      expect(feishuSdk.sentMessages[0]).toMatchObject({
        receive_id_type: "chat_id",
        receive_id: "oc_ops_alert_group",
        msg_type: "post",
      });
      expect(feishuSdk.sentMessages[0]!.content).toContain(
        "Dalton 后端服务不可用，请检查宿主机状态",
      );

      // Health probe ran while backend was down without triggering exit
      await waitForCondition(() => healthProbeUrls.length >= 1);
      expect(healthProbeUrls[0]).toBe("http://127.0.0.1:8000/health");
      expect(onBackendRecoveredExit).not.toHaveBeenCalled();

      // 5. Backend recovers -> health probe detects 200, closes server, and triggers clean exit for launchd restart
      backendDown = false;
      await waitForCondition(() => onBackendRecoveredExit.mock.calls.length === 1);
      expect(onLeaseLost).not.toHaveBeenCalled();
      expect(app.server.listening).toBe(false);
    } finally {
      await app.stop();
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("delivers backend_down in degraded mode using memory-cached backend targets even without ops-alerts.json", async () => {
    const feishuSdk = makeFakeFeishuSdk();
    const backend = createMockBackend();
    let backendDown = false;
    const leaseTtlMs = 140;

    vi.mocked(backend.acquireGatewayLease).mockImplementation(async () => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        granted: true,
        epoch: 1,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });
    vi.mocked(backend.heartbeatGatewayLease).mockImplementation(async (req) => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        ok: true,
        epoch: req.epoch,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });

    const opsAlertTargetsFetcher = vi.fn(async () => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        ok: true,
        revision: 3,
        configured: true,
        targets: ["feishu:chat:oc_ops_cached_from_backend"],
      };
    });

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0002",
      botOpenId: "ou_bot_2",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });

    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 40,
      leaseSafetyMarginMs: 20,
      degradedHealthProbeIntervalMs: 60_000,
      backendHealthCheck: async () => false,
      opsAlertTargetsFetcher,
    });

    try {
      await app.start();
      await waitForCondition(() => opsAlertTargetsFetcher.mock.calls.length >= 1);

      backendDown = true;
      await waitForCondition(async () => {
        const res = await requestGateway(app, "/health", {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        });
        const body = await res.json();
        return body.degraded === true;
      });

      const alertRes = await requestGateway(app, "/internal/ops-alerts", {
        method: "POST",
        headers: {
          "X-Service-Token": TEST_SERVICE_TOKEN,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ code: "backend_down" }),
      });
      expect(alertRes.status).toBe(200);
      expect(feishuSdk.sentMessages).toHaveLength(1);
      expect(feishuSdk.sentMessages[0]?.receive_id).toBe(
        "oc_ops_cached_from_backend",
      );
      expect(feishuSdk.sentMessages[0]?.content).toContain(
        DEFAULT_FIXED_MESSAGES.backend_down,
      );
    } finally {
      await app.stop();
    }
  });

  it("exits immediately on 409 stale_gateway_epoch takeover instead of entering degraded keepalive", async () => {
    const feishuSdk = makeFakeFeishuSdk();
    const backend = createMockBackend();
    let takenOver = false;

    vi.mocked(backend.acquireGatewayLease).mockResolvedValue({
      granted: true,
      epoch: 1,
      expires_at: new Date(Date.now() + 30_000).toISOString(),
    });
    vi.mocked(backend.heartbeatGatewayLease).mockImplementation(async (req) => {
      if (takenOver) {
        throw new StaleGatewayEpochError("Lease held by another instance", {
          status: 409,
          epoch: req.epoch,
        });
      }
      return {
        ok: true,
        epoch: req.epoch,
        expires_at: new Date(Date.now() + 30_000).toISOString(),
      };
    });

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0003",
      botOpenId: "ou_bot_3",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });

    const leaseLostReasons: string[] = [];
    const onBackendRecoveredExit = vi.fn();
    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      leaseTtlSeconds: 30,
      leaseHeartbeatIntervalMs: 30,
      leaseSafetyMarginMs: 10,
      onLeaseLost: (reason) => {
        leaseLostReasons.push(reason);
      },
      onBackendRecoveredExit,
    });

    try {
      await app.start();
      takenOver = true;

      await waitForCondition(() => leaseLostReasons.length > 0);
      expect(leaseLostReasons).toEqual(["heartbeat_stale_epoch"]);
      expect(onBackendRecoveredExit).not.toHaveBeenCalled();
      expect(app.server.listening).toBe(false);
      expect(feishuSdk.getWsCloseCount()).toBe(1);
    } finally {
      await app.stop();
    }
  });

  it("keeps existing exit behavior when credentials were never loaded (startup Vault failure and lease loss without loaded credentials)", async () => {
    // Part A: Startup with DALTON_FEISHU_CREDENTIAL_SOURCE=vault when backend is unavailable fails closed
    await expect(
      prepareGatewayRuntime({
        env: {
          GATEWAY_HOST: "127.0.0.1",
          GATEWAY_PORT: "0",
          DALTON_GATEWAY_MODE: "incoming",
          DALTON_FEISHU_ENABLED: "true",
          DALTON_FEISHU_CREDENTIAL_SOURCE: "vault",
          INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
          DALTON_BACKEND_URL: "http://127.0.0.1:8000",
        },
        fetchImpl: async () => {
          throw new Error("connect ECONNREFUSED 127.0.0.1:8000");
        },
      }),
    ).rejects.toSatisfy(
      (err: unknown) =>
        err instanceof VaultBootstrapError && err.code === "vault_unavailable",
    );

    // Part B: Running gateway with no loaded outbound alert credentials exits on lease expiry
    const backend = createMockBackend();
    let backendDown = false;
    const leaseTtlMs = 120;

    vi.mocked(backend.acquireGatewayLease).mockImplementation(async () => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        granted: true,
        epoch: 1,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });
    vi.mocked(backend.heartbeatGatewayLease).mockImplementation(async (req) => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        ok: true,
        epoch: req.epoch,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });

    const leaseLostReasons: string[] = [];
    const onBackendRecoveredExit = vi.fn();
    const unconfiguredFeishu = new FeishuChannelAdapter({
      appId: "",
      appSecret: "",
    });
    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", unconfiguredFeishu],
      ]),
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 40,
      leaseSafetyMarginMs: 20,
      onLeaseLost: (reason) => {
        leaseLostReasons.push(reason);
      },
      onBackendRecoveredExit,
    });

    try {
      await app.start();
      backendDown = true;

      await waitForCondition(() => leaseLostReasons.length > 0);
      expect(leaseLostReasons[0]).toMatch(/lease_expired_timer|heartbeat_expired/);
      expect(onBackendRecoveredExit).not.toHaveBeenCalled();
      expect(app.server.listening).toBe(false);
    } finally {
      await app.stop();
    }
  });

  it("blocks in-flight HttpBackendClient writes (uploadWorkspaceFileStream and PUT /agent/settings) in alerts-only mode without issuing backend fetches", async () => {
    const feishuSdk = makeFakeFeishuSdk();
    let backendDown = false;
    const leaseTtlMs = 140;

    const backendFetchSpy = vi.fn<typeof fetch>(async (input) => {
      const url = String(input);
      if (backendDown) {
        throw new Error("connect ECONNREFUSED 127.0.0.1:8000");
      }
      if (url.includes("/gateway-lease/acquire")) {
        return new Response(
          JSON.stringify({
            granted: true,
            epoch: 1,
            expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/gateway-lease/heartbeat")) {
        return new Response(
          JSON.stringify({
            ok: true,
            epoch: 1,
            expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/recover")) {
        return new Response(
          JSON.stringify({
            mode: "startup",
            inbound_events: [],
            background_runs: [],
            thread_watches: [],
            automation_runs: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });

    const backend = new HttpBackendClient({
      baseUrl: "http://127.0.0.1:8000",
      serviceToken: TEST_SERVICE_TOKEN,
      fetchImpl: backendFetchSpy,
    });
    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0004",
      botOpenId: "ou_bot_4",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });
    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 40,
      leaseSafetyMarginMs: 20,
      degradedHealthProbeIntervalMs: 60_000,
      backendHealthCheck: async () => false,
      opsAlertTargetsFetcher: async () => {
        throw new Error("backend down");
      },
    });

    try {
      await app.start();

      // Start an in-flight PUT /agent/settings that enters readJsonBody() BEFORE degraded mode,
      // then finishes streaming its request body AFTER entering alerts-only degraded mode.
      let releaseBodyChunk!: () => void;
      const bodyGate = new Promise<void>((resolve) => {
        releaseBodyChunk = resolve;
      });
      let bodyReaderEntered!: () => void;
      const readerEnteredPromise = new Promise<void>((resolve) => {
        bodyReaderEntered = resolve;
      });
      const inFlightPutPromise = new Promise<{
        status: number;
        json(): Promise<Record<string, unknown>>;
      }>((resolveRes) => {
        const reqIter = async function* () {
          bodyReaderEntered();
          await bodyGate;
          yield Buffer.from(
            JSON.stringify({ version: "v1", settings: { feishu: {} } }),
            "utf8",
          );
        };
        const fakeReq = Object.assign(reqIter(), {
          method: "PUT",
          url: "/agent/settings",
          headers: {
            "x-service-token": TEST_SERVICE_TOKEN,
            "x-user-id": "user_1",
            "content-type": "application/json",
          },
          socket: { remoteAddress: "127.0.0.1" },
        });
        let statusCode = 200;
        let responseBody = "";
        const fakeRes = {
          writeHead(code: number) {
            statusCode = code;
            return this;
          },
          end(chunk?: string | Buffer) {
            if (chunk !== undefined) {
              responseBody += Buffer.isBuffer(chunk)
                ? chunk.toString("utf8")
                : String(chunk);
            }
            resolveRes({
              status: statusCode,
              async json() {
                return (responseBody ? JSON.parse(responseBody) : {}) as Record<
                  string,
                  unknown
                >;
              },
            });
          },
        };
        app.server.emit("request", fakeReq, fakeRes);
      });
      await readerEnteredPromise;

      // Transition into alerts-only degraded mode
      backendDown = true;
      await waitForCondition(async () => {
        const res = await requestGateway(app, "/health", {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        });
        const body = await res.json();
        return body.degraded === true;
      });

      const fetchCountAfterDegraded = backendFetchSpy.mock.calls.length;

      // 1) Release the in-flight PUT /agent/settings body -> blocked by HttpBackendClient without issuing a fetch
      releaseBodyChunk();
      const putRes = await inFlightPutPromise;
      expect(putRes.status).toBe(503);
      expect(await putRes.json()).toMatchObject({
        ok: false,
        code: "backend_unavailable",
      });

      // 2) Direct putChannelSettings call -> rejected with BackendAlertsOnlyError
      await expect(
        backend.putChannelSettings({
          user_id: "user_1",
          version: "v1",
          settings: {},
        }),
      ).rejects.toBeInstanceOf(BackendAlertsOnlyError);

      // 3) In-flight attachment upload (uploadWorkspaceFileStream) -> rejected with BackendAlertsOnlyError
      await expect(
        backend.uploadWorkspaceFileStream({
          userId: "user_1",
          workspaceId: "ws_1",
          workspacePath: "uploads/report.txt",
          filename: "report.txt",
          mimeType: "text/plain",
          platform: "feishu",
          stream: new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(new Uint8Array([1, 2, 3]));
              controller.close();
            },
          }),
        }),
      ).rejects.toBeInstanceOf(BackendAlertsOnlyError);

      // Zero new backend HTTP requests were issued after entering alerts-only mode
      expect(backendFetchSpy.mock.calls.length).toBe(fetchCountAfterDegraded);
    } finally {
      await app.stop();
    }
  });

  it("exits via onLeaseLost when a late in-flight heartbeat returns 409 stale_gateway_epoch after entering alerts-only keepalive", async () => {
    const feishuSdk = makeFakeFeishuSdk();
    const backend = createMockBackend();
    const leaseTtlMs = 140;

    let heartbeatStarted!: () => void;
    const heartbeatStartedPromise = new Promise<void>((resolve) => {
      heartbeatStarted = resolve;
    });
    let rejectLateHeartbeat!: (err: unknown) => void;
    let heartbeatCalls = 0;

    vi.mocked(backend.acquireGatewayLease).mockResolvedValue({
      granted: true,
      epoch: 1,
      expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
    });
    vi.mocked(backend.heartbeatGatewayLease).mockImplementation(async () => {
      heartbeatCalls += 1;
      if (heartbeatCalls === 1) {
        heartbeatStarted();
        return await new Promise((_, reject) => {
          rejectLateHeartbeat = reject;
        });
      }
      throw new Error("should not start overlapping heartbeat");
    });

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0005",
      botOpenId: "ou_bot_5",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });

    const leaseLostReasons: string[] = [];
    const onBackendRecoveredExit = vi.fn();
    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 30,
      leaseSafetyMarginMs: 10,
      degradedHealthProbeIntervalMs: 60_000,
      backendHealthCheck: async () => false,
      onLeaseLost: (reason) => {
        leaseLostReasons.push(reason);
      },
      onBackendRecoveredExit,
    });

    try {
      await app.start();
      await heartbeatStartedPromise;

      // Lease expires locally while heartbeat #1 is still in-flight -> enters alerts-only keepalive
      await waitForCondition(async () => {
        const res = await requestGateway(app, "/health", {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        });
        const body = await res.json();
        return body.degraded === true;
      });
      expect(leaseLostReasons).toEqual([]);
      expect(app.server.listening).toBe(true);

      // Late heartbeat #1 now arrives with 409 stale_gateway_epoch -> must exit via onLeaseLost
      rejectLateHeartbeat(
        new StaleGatewayEpochError("Lease taken over by another instance", {
          status: 409,
          epoch: 1,
        }),
      );

      await waitForCondition(() => leaseLostReasons.length > 0);
      expect(leaseLostReasons).toEqual(["heartbeat_stale_epoch"]);
      expect(onBackendRecoveredExit).not.toHaveBeenCalled();
      expect(app.server.listening).toBe(false);
    } finally {
      await app.stop();
    }
  });

  it("exits directly when lease expires due to HTTP 401 auth error on heartbeat instead of entering degraded keepalive", async () => {
    const feishuSdk = makeFakeFeishuSdk();
    const backend = createMockBackend();
    const leaseTtlMs = 130;

    vi.mocked(backend.acquireGatewayLease).mockResolvedValue({
      granted: true,
      epoch: 1,
      expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
    });
    vi.mocked(backend.heartbeatGatewayLease).mockRejectedValue(
      new BackendHttpError("Unauthorized", 401, { detail: "Invalid token" }),
    );

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0006",
      botOpenId: "ou_bot_6",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });

    const leaseLostReasons: string[] = [];
    const onBackendRecoveredExit = vi.fn();
    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 35,
      leaseSafetyMarginMs: 10,
      degradedHealthProbeIntervalMs: 60_000,
      backendHealthCheck: async () => false,
      onLeaseLost: (reason) => {
        leaseLostReasons.push(reason);
      },
      onBackendRecoveredExit,
    });

    try {
      await app.start();
      await waitForCondition(() => leaseLostReasons.length > 0);
      expect(leaseLostReasons[0]).toMatch(/lease_expired_timer|heartbeat_expired/);
      expect(onBackendRecoveredExit).not.toHaveBeenCalled();
      expect(app.server.listening).toBe(false);
    } finally {
      await app.stop();
    }
  });

  it("keeps /internal/ops-alerts/test returning 503 while shutting down (SIGTERM/app.stop) from alerts-only degraded mode", async () => {
    const feishuSdk = makeFakeFeishuSdk();
    const backend = createMockBackend();
    let backendDown = false;
    const leaseTtlMs = 130;

    vi.mocked(backend.acquireGatewayLease).mockImplementation(async () => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        granted: true,
        epoch: 1,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });
    vi.mocked(backend.heartbeatGatewayLease).mockImplementation(async (req) => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        ok: true,
        epoch: req.epoch,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0007",
      botOpenId: "ou_bot_7",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });

    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 35,
      leaseSafetyMarginMs: 10,
      degradedHealthProbeIntervalMs: 60_000,
      backendHealthCheck: async () => false,
    });

    let releaseServerClose: () => void = () => {};
    try {
      await app.start();
      backendDown = true;
      await waitForCondition(async () => {
        const res = await requestGateway(app, "/health", {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        });
        const body = await res.json();
        return body.degraded === true;
      });

      // Pause server.close() mid-shutdown to verify /internal/ops-alerts/test stays 503 until listener is closed
      const origClose = app.server.close.bind(app.server);
      let closeStarted!: () => void;
      const closeStartedPromise = new Promise<void>((resolve) => {
        closeStarted = resolve;
      });
      const closeGate = new Promise<void>((resolve) => {
        releaseServerClose = resolve;
      });
      app.server.close = ((cb?: (err?: Error) => void) => {
        closeStarted();
        void closeGate.then(() => {
          origClose(cb);
        });
        return app.server;
      }) as typeof app.server.close;

      const stopPromise = app.stop();
      await closeStartedPromise;

      const midStopTestRes = await requestGateway(
        app,
        "/internal/ops-alerts/test",
        {
          method: "POST",
          headers: {
            "X-Service-Token": TEST_SERVICE_TOKEN,
            "Content-Type": "application/json",
          },
          body: JSON.stringify({ target: "feishu:chat:oc_ops_alert_group" }),
        },
      );
      expect(midStopTestRes.status).toBe(503);
      expect(await midStopTestRes.json()).toMatchObject({
        ok: false,
        code: "backend_unavailable",
      });
      expect(feishuSdk.sentMessages).toHaveLength(0);

      releaseServerClose();
      await stopPromise;
      expect(app.server.listening).toBe(false);
    } finally {
      releaseServerClose();
      await app.stop();
    }
  });

  it("exits via onLeaseLost when a late in-flight heartbeat fails with HTTP 401 auth error after entering alerts-only keepalive", async () => {
    const feishuSdk = makeFakeFeishuSdk();
    const backend = createMockBackend();
    const leaseTtlMs = 140;

    let heartbeatStarted!: () => void;
    const heartbeatStartedPromise = new Promise<void>((resolve) => {
      heartbeatStarted = resolve;
    });
    let rejectLateHeartbeat!: (err: unknown) => void;
    let heartbeatCalls = 0;

    vi.mocked(backend.acquireGatewayLease).mockResolvedValue({
      granted: true,
      epoch: 1,
      expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
    });
    vi.mocked(backend.heartbeatGatewayLease).mockImplementation(async () => {
      heartbeatCalls += 1;
      if (heartbeatCalls === 1) {
        heartbeatStarted();
        return await new Promise((_, reject) => {
          rejectLateHeartbeat = reject;
        });
      }
      throw new Error("should not start overlapping heartbeat");
    });

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0008",
      botOpenId: "ou_bot_8",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });

    const leaseLostReasons: string[] = [];
    const onBackendRecoveredExit = vi.fn();
    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 30,
      leaseSafetyMarginMs: 10,
      degradedHealthProbeIntervalMs: 60_000,
      backendHealthCheck: async () => false,
      onLeaseLost: (reason) => {
        leaseLostReasons.push(reason);
      },
      onBackendRecoveredExit,
    });

    try {
      await app.start();
      await heartbeatStartedPromise;

      // Lease expires locally while heartbeat #1 is still in-flight -> enters alerts-only keepalive
      await waitForCondition(async () => {
        const res = await requestGateway(app, "/health", {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        });
        const body = await res.json();
        return body.degraded === true;
      });
      expect(leaseLostReasons).toEqual([]);
      expect(app.server.listening).toBe(true);

      // Late heartbeat #1 now arrives with HTTP 401 auth failure -> must exit via onLeaseLost
      rejectLateHeartbeat(
        new BackendHttpError("Unauthorized", 401, { detail: "Invalid token" }),
      );

      await waitForCondition(() => leaseLostReasons.length > 0);
      expect(leaseLostReasons).toEqual(["heartbeat_auth_failed"]);
      expect(onBackendRecoveredExit).not.toHaveBeenCalled();
      expect(app.server.listening).toBe(false);
    } finally {
      await app.stop();
    }
  });

  it("rejects an in-flight POST /internal/ops-alerts/test with 503 if degraded mode begins while reading its request body", async () => {
    const feishuSdk = makeFakeFeishuSdk();
    const backend = createMockBackend();
    let backendDown = false;
    const leaseTtlMs = 140;

    vi.mocked(backend.acquireGatewayLease).mockImplementation(async () => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        granted: true,
        epoch: 1,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });
    vi.mocked(backend.heartbeatGatewayLease).mockImplementation(async (req) => {
      if (backendDown) {
        throw new Error("backend down");
      }
      return {
        ok: true,
        epoch: req.epoch,
        expires_at: new Date(Date.now() + leaseTtlMs).toISOString(),
      };
    });

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_vault_loaded_app",
      appSecret: "test-secret-not-real-vault-memory-0009",
      botOpenId: "ou_bot_9",
      client: feishuSdk.client,
      wsClientFactory: feishuSdk.wsClientFactory,
    });

    const config = loadConfig({
      GATEWAY_HOST: "127.0.0.1",
      GATEWAY_PORT: "0",
      DALTON_GATEWAY_MODE: "incoming",
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    });

    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      leaseTtlSeconds: 1,
      leaseHeartbeatIntervalMs: 35,
      leaseSafetyMarginMs: 10,
      degradedHealthProbeIntervalMs: 60_000,
      backendHealthCheck: async () => false,
    });

    try {
      await app.start();

      // Start POST /internal/ops-alerts/test BEFORE degraded mode; hold body stream open
      let releaseBodyChunk!: () => void;
      const bodyGate = new Promise<void>((resolve) => {
        releaseBodyChunk = resolve;
      });
      let bodyReaderEntered!: () => void;
      const readerEnteredPromise = new Promise<void>((resolve) => {
        bodyReaderEntered = resolve;
      });

      const inFlightTestAlertPromise = new Promise<{
        status: number;
        json(): Promise<Record<string, unknown>>;
      }>((resolveRes) => {
        const reqIter = async function* () {
          bodyReaderEntered();
          await bodyGate;
          yield Buffer.from(
            JSON.stringify({ target: "feishu:chat:oc_ops_alert_group" }),
            "utf8",
          );
        };
        const fakeReq = Object.assign(reqIter(), {
          method: "POST",
          url: "/internal/ops-alerts/test",
          headers: {
            "x-service-token": TEST_SERVICE_TOKEN,
            "content-type": "application/json",
          },
          socket: { remoteAddress: "127.0.0.1" },
        });
        let statusCode = 200;
        let responseBody = "";
        const fakeRes = {
          writeHead(code: number) {
            statusCode = code;
            return this;
          },
          end(chunk?: string | Buffer) {
            if (chunk !== undefined) {
              responseBody += Buffer.isBuffer(chunk)
                ? chunk.toString("utf8")
                : String(chunk);
            }
            resolveRes({
              status: statusCode,
              async json() {
                return (responseBody ? JSON.parse(responseBody) : {}) as Record<
                  string,
                  unknown
                >;
              },
            });
          },
        };
        app.server.emit("request", fakeReq, fakeRes);
      });
      await readerEnteredPromise;

      // Enter alerts-only degraded mode while request body is still streaming
      backendDown = true;
      await waitForCondition(async () => {
        const res = await requestGateway(app, "/health", {
          headers: { "X-Service-Token": TEST_SERVICE_TOKEN },
        });
        const body = await res.json();
        return body.degraded === true;
      });

      // Finish streaming body -> must re-check degraded state and reject with 503 without sending
      releaseBodyChunk();
      const res = await inFlightTestAlertPromise;
      expect(res.status).toBe(503);
      expect(await res.json()).toMatchObject({
        ok: false,
        code: "backend_unavailable",
      });
      expect(feishuSdk.sentMessages).toHaveLength(0);
    } finally {
      await app.stop();
    }
  });
});
