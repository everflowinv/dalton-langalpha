import { describe, expect, it } from "vitest";
import {
  applyDeploymentRuntimeCredentials,
  loadConfig,
} from "../src/config.js";
import {
  createSubsystemLogger,
  type LoggerSink,
} from "../src/shared/logger.js";
import type { LoadedDeploymentRuntimeCredentials } from "../src/vault-credentials.js";
import { TEST_SERVICE_TOKEN } from "./helpers.js";

const SAMPLE_RUNTIME: LoadedDeploymentRuntimeCredentials = {
  revision: 3,
  webBaseUrl: "https://everflow.example.com",
  colleagueDispatchEnabled: false,
  statusFeedback: {
    enabled: true,
    platforms: { feishu: true, discord: true, weixin: true },
  },
  feishu: {
    enabled: true,
    appId: "cli_fetched_feishu_id",
    appSecret: "test-secret-not-real-fetched-feishu-0001",
  },
  discord: {
    enabled: true,
    botToken: "test-secret-not-real-fetched-discord-0002",
    applicationId: "999888777666555444",
  },
  weixin: {
    enabled: true,
  },
};

function createRecordingLogger(): {
  logger: ReturnType<typeof createSubsystemLogger>;
  warns: string[];
} {
  const warns: string[] = [];
  const sink: LoggerSink = {
    info: () => {},
    warn: (line: string) => {
      warns.push(line);
    },
    error: () => {},
  };
  return {
    logger: createSubsystemLogger("test/config", { sink }),
    warns,
  };
}

describe("Gateway config defaults and deployment credential overrides", () => {
  it('defaults feishuCredentialSource to "env" even in outgoing mode with DALTON_FEISHU_ENABLED=true', () => {
    const incomingCfg = loadConfig({
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_FEISHU_ENABLED: "true",
    });
    expect(incomingCfg.mode).toBe("incoming");
    expect(incomingCfg.feishuCredentialSource).toBe("env");

    const outgoingCfg = loadConfig({
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_GATEWAY_MODE: "outgoing",
      DALTON_FEISHU_ENABLED: "true",
    });
    expect(outgoingCfg.mode).toBe("outgoing");
    expect(outgoingCfg.feishuCredentialSource).toBe("env");
  });

  it("overrides fetched credentials only when the full process-env pair is present", () => {
    const env = {
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
      DALTON_FEISHU_APP_ID: "cli_env_override_id",
      DALTON_FEISHU_APP_SECRET: "test-secret-not-real-env-feishu-0003",
      DALTON_DISCORD_BOT_TOKEN: "test-secret-not-real-env-discord-0004",
      DALTON_DISCORD_APPLICATION_ID: "111222333444555666",
    };
    const base = loadConfig(env);
    const { logger, warns } = createRecordingLogger();

    const applied = applyDeploymentRuntimeCredentials(
      base,
      SAMPLE_RUNTIME,
      env,
      logger,
    );
    expect(applied.channels.feishu.appId).toBe("cli_env_override_id");
    expect(applied.channels.feishu.appSecret).toBe(
      "test-secret-not-real-env-feishu-0003",
    );
    expect(applied.channels.discord.botToken).toBe(
      "test-secret-not-real-env-discord-0004",
    );
    expect(applied.channels.discord.applicationId).toBe("111222333444555666");
    expect(warns).toEqual([]);
  });

  it("falls back to fetched runtime credentials and warns with key names only on half-pair env overrides", () => {
    const partialFeishuSecret = "test-secret-not-real-partial-feishu-0005";
    const partialDiscordToken = "test-secret-not-real-partial-discord-0006";

    // Case A: only Feishu secret + only Discord token set in process env
    const envA = {
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
      DALTON_FEISHU_APP_SECRET: partialFeishuSecret,
      DALTON_DISCORD_BOT_TOKEN: partialDiscordToken,
    };
    const { logger: loggerA, warns: warnsA } = createRecordingLogger();
    const appliedA = applyDeploymentRuntimeCredentials(
      loadConfig(envA),
      SAMPLE_RUNTIME,
      envA,
      loggerA,
    );
    expect(appliedA.channels.feishu.appId).toBe(SAMPLE_RUNTIME.feishu.appId);
    expect(appliedA.channels.feishu.appSecret).toBe(
      SAMPLE_RUNTIME.feishu.appSecret,
    );
    expect(appliedA.channels.discord.botToken).toBe(
      SAMPLE_RUNTIME.discord.botToken,
    );
    expect(appliedA.channels.discord.applicationId).toBe(
      SAMPLE_RUNTIME.discord.applicationId,
    );
    expect(warnsA).toHaveLength(2);
    const combinedA = warnsA.join("\n");
    expect(combinedA).toContain("DALTON_FEISHU_APP_SECRET");
    expect(combinedA).toContain("DALTON_FEISHU_APP_ID");
    expect(combinedA).toContain("DALTON_DISCORD_BOT_TOKEN");
    expect(combinedA).toContain("DALTON_DISCORD_APPLICATION_ID");
    expect(combinedA).not.toContain(partialFeishuSecret);
    expect(combinedA).not.toContain(partialDiscordToken);
    expect(combinedA).not.toContain(SAMPLE_RUNTIME.feishu.appSecret);
    expect(combinedA).not.toContain(SAMPLE_RUNTIME.discord.botToken);

    // Case B: only Feishu appId + only Discord applicationId set in process env
    const envB = {
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      DALTON_FEISHU_CREDENTIAL_SOURCE: "deployment",
      DALTON_FEISHU_APP_ID: "cli_partial_only_id",
      DALTON_DISCORD_APPLICATION_ID: "222333444555666777",
    };
    const { logger: loggerB, warns: warnsB } = createRecordingLogger();
    const appliedB = applyDeploymentRuntimeCredentials(
      loadConfig(envB),
      SAMPLE_RUNTIME,
      envB,
      loggerB,
    );
    expect(appliedB.channels.feishu.appId).toBe(SAMPLE_RUNTIME.feishu.appId);
    expect(appliedB.channels.feishu.appSecret).toBe(
      SAMPLE_RUNTIME.feishu.appSecret,
    );
    expect(appliedB.channels.discord.botToken).toBe(
      SAMPLE_RUNTIME.discord.botToken,
    );
    expect(appliedB.channels.discord.applicationId).toBe(
      SAMPLE_RUNTIME.discord.applicationId,
    );
    expect(warnsB).toHaveLength(2);
    const combinedB = warnsB.join("\n");
    expect(combinedB).toContain("DALTON_FEISHU_APP_ID");
    expect(combinedB).toContain("DALTON_FEISHU_APP_SECRET");
    expect(combinedB).toContain("DALTON_DISCORD_APPLICATION_ID");
    expect(combinedB).toContain("DALTON_DISCORD_BOT_TOKEN");
    expect(combinedB).not.toContain("cli_partial_only_id");
    expect(combinedB).not.toContain("222333444555666777");
  });
});
