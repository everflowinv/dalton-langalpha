import { chmodSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import {
  applyDeploymentRuntimeCredentials,
  loadConfig,
} from "../src/config.js";
import { prepareGatewayRuntime } from "../src/main.js";
import {
  createSubsystemLogger,
  type LoggerSink,
} from "../src/shared/logger.js";
import {
  loadRuntimeCredentialsFromDeployment,
  VaultBootstrapError,
} from "../src/vault-credentials.js";
import { TEST_SERVICE_TOKEN } from "./helpers.js";

const SAMPLE_RUNTIME_PAYLOAD = {
  revision: 7,
  web_base_url: "https://everflow.example.com/",
  colleague_dispatch_enabled: false,
  status_feedback: {
    enabled: true,
    platforms: {
      feishu: true,
      discord: false,
      weixin: true,
    },
  },
  feishu: {
    enabled: true,
    app_id: "cli_deploy_app_1",
    app_secret: "test-secret-not-real-feishu-deploy-0001",
  },
  discord: {
    enabled: true,
    bot_token: "test-secret-not-real-discord-deploy-0002",
    application_id: "123456789012345678",
  },
  weixin: {
    enabled: true,
  },
};

function makeSecureEnvFile(lines: string[]): { dir: string; path: string } {
  const dir = mkdtempSync(join(tmpdir(), "dalton-gw-deploy-"));
  const filePath = join(dir, "channel-gateway.env");
  writeFileSync(filePath, `${lines.join("\n")}\n`, { mode: 0o600 });
  chmodSync(filePath, 0o600);
  return { dir, path: filePath };
}

describe("Deployment runtime credentials bootstrap (Batch 3 Step 3a)", () => {
  it('keeps default feishuCredentialSource as "env" and rejects invalid source values', () => {
    const defaultCfg = loadConfig({
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
    });
    expect(defaultCfg.feishuCredentialSource).toBe("env");

    const deployCfg = loadConfig({
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
    });
    expect(deployCfg.feishuCredentialSource).toBe("deployment");

    expect(() =>
      loadConfig({
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_FEISHU_CREDENTIAL_SOURCE: "invalid_mode",
      }),
    ).toThrow(/Invalid DALTON_FEISHU_CREDENTIAL_SOURCE/);
  });

  it('rejects plaintext Feishu and Discord secrets in channel-gateway.env under "deployment" mode', () => {
    const clean = makeSecureEnvFile([
      `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}`,
    ]);
    try {
      const cfg = loadConfig({
        DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
        DALTON_CHANNEL_GATEWAY_ENV_FILE: clean.path,
      });
      expect(cfg.serviceToken).toBe(TEST_SERVICE_TOKEN);
      expect(cfg.feishuCredentialSource).toBe("deployment");
    } finally {
      rmSync(clean.dir, { recursive: true, force: true });
    }

    const withDiscordSecret = makeSecureEnvFile([
      `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}`,
      "DALTON_DISCORD_BOT_TOKEN=plaintext-discord-secret-not-real-0001",
    ]);
    try {
      expect(() =>
        loadConfig({
          DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
          DALTON_CHANNEL_GATEWAY_ENV_FILE: withDiscordSecret.path,
        }),
      ).toThrowError(VaultBootstrapError);
      try {
        loadConfig({
          DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
          DALTON_CHANNEL_GATEWAY_ENV_FILE: withDiscordSecret.path,
        });
      } catch (err) {
        expect(err).toBeInstanceOf(VaultBootstrapError);
        const vErr = err as VaultBootstrapError;
        expect(vErr.code).toBe("plaintext_channel_credentials_forbidden");
        expect(vErr.missing).toEqual(["DALTON_DISCORD_BOT_TOKEN"]);
        expect(vErr.message).not.toContain("plaintext-discord-secret");
      }
    } finally {
      rmSync(withDiscordSecret.dir, { recursive: true, force: true });
    }

    const withFeishuAndModeInFile = makeSecureEnvFile([
      `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}`,
      "DALTON_FEISHU_CREDENTIAL_SOURCE=deployment",
      "DALTON_FEISHU_APP_SECRET=plaintext-feishu-secret-not-real-0002",
    ]);
    try {
      expect(() =>
        loadConfig({
          DALTON_CHANNEL_GATEWAY_ENV_FILE: withFeishuAndModeInFile.path,
        }),
      ).toThrowError(VaultBootstrapError);
    } finally {
      rmSync(withFeishuAndModeInFile.dir, { recursive: true, force: true });
    }
  });

  it("loads startup runtime credentials from backend endpoint and redacts logs", async () => {
    const logged: string[] = [];
    const sink: LoggerSink = {
      debug: (line: string) => {
        logged.push(line);
      },
      info: (line: string) => {
        logged.push(line);
      },
      warn: (line: string) => {
        logged.push(line);
      },
      error: (line: string) => {
        logged.push(line);
      },
    };
    const logger = createSubsystemLogger("test/runtime-creds", { sink });

    let capturedUrl = "";
    let capturedToken = "";
    const fetchImpl: typeof fetch = async (input, init) => {
      capturedUrl = String(input);
      const headers = new Headers(init?.headers);
      capturedToken = headers.get("X-Service-Token") ?? "";
      return new Response(JSON.stringify(SAMPLE_RUNTIME_PAYLOAD), {
        status: 200,
        headers: {
          "Content-Type": "application/json",
          "Cache-Control": "no-store",
        },
      });
    };

    const loaded = await loadRuntimeCredentialsFromDeployment({
      backendUrl: "http://127.0.0.1:8000/",
      serviceToken: TEST_SERVICE_TOKEN,
      fetchImpl,
      logger,
    });

    expect(capturedUrl).toBe(
      "http://127.0.0.1:8000/api/v1/dalton/channels/internal/runtime-credentials",
    );
    expect(capturedToken).toBe(TEST_SERVICE_TOKEN);
    expect(loaded).toEqual({
      revision: 7,
      webBaseUrl: "https://everflow.example.com",
      colleagueDispatchEnabled: false,
      statusFeedback: {
        enabled: true,
        platforms: {
          feishu: true,
          discord: false,
          weixin: true,
        },
      },
      feishu: {
        enabled: true,
        appId: "cli_deploy_app_1",
        appSecret: "test-secret-not-real-feishu-deploy-0001",
      },
      discord: {
        enabled: true,
        botToken: "test-secret-not-real-discord-deploy-0002",
        applicationId: "123456789012345678",
      },
      weixin: {
        enabled: true,
      },
    });

    const serializedLogs = JSON.stringify(logged);
    expect(serializedLogs).not.toContain("test-secret-not-real-feishu-deploy-0001");
    expect(serializedLogs).not.toContain("test-secret-not-real-discord-deploy-0002");
  });

  it("fails closed on auth, redirect, malformed schema, and invalid Bot prefix responses", async () => {
    await expect(
      loadRuntimeCredentialsFromDeployment({
        backendUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => new Response("{}", { status: 401 }),
      }),
    ).rejects.toMatchObject({ code: "vault_auth_failed" });

    await expect(
      loadRuntimeCredentialsFromDeployment({
        backendUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () =>
          new Response(null, { status: 302, headers: { Location: "https://evil.example" } }),
      }),
    ).rejects.toMatchObject({ code: "vault_redirect_rejected" });

    await expect(
      loadRuntimeCredentialsFromDeployment({
        backendUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () =>
          new Response(JSON.stringify({ revision: 1 }), { status: 200 }),
      }),
    ).rejects.toMatchObject({ code: "vault_malformed_response" });

    await expect(
      loadRuntimeCredentialsFromDeployment({
        backendUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () =>
          new Response(
            JSON.stringify({
              ...SAMPLE_RUNTIME_PAYLOAD,
              discord: {
                enabled: true,
                bot_token: "Bot bad-prefixed-token",
                application_id: "",
              },
            }),
            { status: 200 },
          ),
      }),
    ).rejects.toMatchObject({
      code: "vault_credentials_invalid",
      missing: ["DALTON_DISCORD_BOT_TOKEN"],
    });
  });

  it("prepareGatewayRuntime fetches runtime credentials once in deployment mode and honors explicit env overrides", async () => {
    let fetchCalls = 0;
    const fetchImpl: typeof fetch = async (input) => {
      const url = String(input);
      if (url.endsWith("/api/v1/dalton/channels/internal/runtime-credentials")) {
        fetchCalls += 1;
        return new Response(JSON.stringify(SAMPLE_RUNTIME_PAYLOAD), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response("{}", { status: 200 });
    };

    // 1. Incoming deployment mode without explicit B5 overrides loads all adapters from backend
    const runtime = await prepareGatewayRuntime({
      env: {
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_BACKEND_URL: "http://127.0.0.1:8000",
        DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
      },
      fetchImpl,
    });
    expect(fetchCalls).toBe(1);
    expect(runtime.config.webBaseUrl).toBe("https://everflow.example.com");
    expect(runtime.config.colleagueDispatchEnabled).toBe(false);
    expect(runtime.config.statusFeedback).toEqual({
      enabled: true,
      platforms: { feishu: true, discord: false, weixin: true },
    });
    expect(runtime.adapters.has("feishu")).toBe(true);
    expect(runtime.adapters.has("discord")).toBe(true);
    expect(runtime.adapters.has("weixin")).toBe(true);

    // 2. Explicit process env overrides take precedence for runtime settings,
    //    while channel enablement in deployment mode always follows backend capabilities
    const overridden = await prepareGatewayRuntime({
      env: {
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_BACKEND_URL: "http://127.0.0.1:8000",
        DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
        WEB_BASE_URL: "https://override.example.com/",
        DALTON_FEISHU_ENABLED: "false",
        DALTON_DISCORD_ENABLED: "false",
        DALTON_WEIXIN_ENABLED: "false",
        DALTON_DISCORD_STATUS_FEEDBACK_ENABLED: "true",
        DALTON_COLLEAGUE_DISPATCH_ENABLED: "true",
      },
      fetchImpl,
    });
    expect(overridden.config.webBaseUrl).toBe("https://override.example.com");
    expect(overridden.config.colleagueDispatchEnabled).toBe(true);
    expect(overridden.config.statusFeedback?.platforms.discord).toBe(true);
    expect(overridden.adapters.has("feishu")).toBe(true);
    expect(overridden.adapters.has("discord")).toBe(true);
    expect(overridden.adapters.has("weixin")).toBe(true);

    // 3. Outgoing mode always keeps weixin disabled even when runtime payload has weixin.enabled=true
    const outgoingBase = loadConfig({
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
      DALTON_GATEWAY_MODE: "outgoing",
    });
    const outgoingApplied = applyDeploymentRuntimeCredentials(
      outgoingBase,
      {
        revision: 7,
        webBaseUrl: "https://everflow.example.com",
        colleagueDispatchEnabled: true,
        statusFeedback: {
          enabled: true,
          platforms: { feishu: true, discord: true, weixin: true },
        },
        feishu: { enabled: true, appId: "cli_1", appSecret: "sec_1" },
        discord: { enabled: true, botToken: "tok_1", applicationId: "" },
        weixin: { enabled: true },
      },
      { DALTON_GATEWAY_MODE: "outgoing" },
    );
    expect(outgoingApplied.channels.weixin.enabled).toBe(false);
    expect(outgoingApplied.channels.feishu.enabled).toBe(true);
    expect(outgoingApplied.channels.discord.enabled).toBe(true);

    // 4. prepareGatewayRuntime passes logger so half-pair env override warns (key names only) and uses fetched pair
    const halfPairWarns: string[] = [];
    const halfPairLogger = createSubsystemLogger("test/half-pair", {
      sink: {
        info: () => {},
        warn: (line) => halfPairWarns.push(line),
        error: () => {},
      },
    });
    const halfPairRuntime = await prepareGatewayRuntime({
      env: {
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_BACKEND_URL: "http://127.0.0.1:8000",
        DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
        DALTON_FEISHU_APP_ID: "cli_partial_only_env",
      },
      fetchImpl,
      logger: halfPairLogger,
    });
    expect(halfPairRuntime.config.channels.feishu.appId).toBe("cli_deploy_app_1");
    expect(halfPairRuntime.config.channels.feishu.appSecret).toBe(
      "test-secret-not-real-feishu-deploy-0001",
    );
    expect(halfPairWarns.join("\n")).toContain("DALTON_FEISHU_APP_ID");
    expect(halfPairWarns.join("\n")).toContain("DALTON_FEISHU_APP_SECRET");
    expect(halfPairWarns.join("\n")).not.toContain("cli_partial_only_env");
    expect(halfPairWarns.join("\n")).not.toContain(
      "test-secret-not-real-feishu-deploy-0001",
    );
  });
});
